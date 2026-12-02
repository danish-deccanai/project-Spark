"""Runs the independent decision for auditable versions and applies the stage comparison."""
from __future__ import annotations

from sqlalchemy import delete, select

from .. import config
from ..checks import rule_checks
from ..db import AuditDecision, Evidence, Finding, Run, StageSubmission, TaskVersion
from ..findings import Issue
from ..pipeline import _save, apply_decision
from . import extract, rules_engine

CONFIDENCE = {"high": 0.85, "medium": 0.7, "low": 0.4}
REVIEW_BELOW = 0.6


def _confidence(cmp: dict, decision: rules_engine.Decision) -> tuple[float, list[str]]:
    """Confidence from the evidence, not only the model's own rating (it said 0.9 on every task, right or wrong).
    Returns the score and the reasons that moved it."""
    score = CONFIDENCE.get(cmp.get("confidence", "medium"), 0.7)
    why: list[str] = []

    def adj(delta: float, reason: str) -> None:
        nonlocal score
        score += delta
        why.append(f"{reason} ({delta:+.2f})")

    if any(e.startswith("barcode") for e in decision.evidence):
        adj(+0.1, "barcodes match")
    if decision.resolved_missing:
        adj(-0.05 * min(decision.resolved_missing, 3), f"{decision.resolved_missing} missing value(s) inferred")
    if cmp.get("page_conflict"):
        adj(-0.15, "a page contradicts itself")
    if decision.match_type == "exact_match" and cmp.get("images_match") is False:
        adj(-0.2, "images do not match")
    if decision.match_type in ("exact_match", "incorrect_match") and cmp.get("linked_variant") == "unclear":
        adj(-0.15, "linked variant unclear")
    if "search_results" in (cmp.get("reference_page"), cmp.get("competitor_page")) \
            and decision.match_type not in ("competitor_page_problem", "reference_page_problem"):
        adj(-0.15, "search results page")
    if decision.match_type == "incorrect_match" and decision.check_id == "C7":
        attrs = cmp.get("attributes") or {}
        if decision.deciding_attributes and all((attrs.get(a) or {}).get("kind") == "descriptive"
                                                for a in decision.deciding_attributes):
            adj(-0.2, "only descriptive attributes differ")
    if decision.match_type == "not_sure":
        # The agent's Not Sure calls were wrong 4 times out of 4 in the 19-task benchmark: always ask a human.
        score = min(score, 0.55)
        why.append("Not Sure is always confirmed by a human (capped at 0.55)")
    if decision.ambiguous:
        score = min(score, 0.5)
        why.append("rule not settled for this case (capped at 0.5)")
    return round(max(0.05, min(score, 0.97)), 2), why


def decide_version(session, run: Run, version: TaskVersion, client=None) -> AuditDecision | None:
    # A re-decision replaces the earlier agent findings for this version.
    session.execute(delete(Finding).where(Finding.alloc_id == version.alloc_id, Finding.source == "agent"))
    ev = {e.kind: e for e in session.scalars(select(Evidence).where(Evidence.alloc_id == version.alloc_id))}
    ref, oc = ev.get("reference_screenshot"), ev.get("competitor_screenshot")
    if not (ref and oc and ref.status == "stored" and oc.status == "stored"):
        return None

    task = version.task
    try:
        ext = extract.extract(ref.local_path, oc.local_path, task.wrt_link, task.comp_link, client=client)
    except extract.ExtractionError as exc:
        _save(session, run, version, "agent", [Issue("AG", "Info", "extraction_failed", str(exc), needs_review=True)])
        return None

    cmp = ext.comparison
    d = rules_engine.decide(cmp)
    conf, conf_why = _confidence(cmp, d)
    cmp["confidence_reasons"] = conf_why
    cmp["evidence"] = d.evidence
    explanation = d.explanation + (f" Reviewer note: {cmp['notes']}" if cmp.get("notes") else "")
    decision = AuditDecision(
        alloc_id=version.alloc_id, match_type=d.match_type, check_id=d.check_id,
        deciding_attributes=d.deciding_attributes, comparison=cmp, explanation=explanation, confidence=conf,
        needs_review=d.match_type is None or d.ambiguous or conf < REVIEW_BELOW,
        model=ext.model, prompt_version=extract.PROMPT_VERSION, rules_version=str(config.rules()["version"]),
    )
    session.add(decision)
    session.flush()
    apply_decision(session, run, version, decision)

    # Checks that need what the model read from the screenshots (SQC stage owns the screenshots).
    sqc = session.scalar(select(StageSubmission).where(StageSubmission.alloc_id == version.alloc_id,
                                                        StageSubmission.stage == "sqc"))
    extra: list[Issue] = []
    oos = cmp.get("out_of_stock") or {}
    if (oos.get("ref") or oos.get("oc")) and sqc and not rule_checks.mentions_out_of_stock(sqc.comment):
        side = "reference" if oos.get("ref") else "competitor"
        extra.append(Issue("R8", "Minor", "out_of_stock_not_mentioned",
                           f"The {side} page shows the product as out of stock, but the comment does not say so",
                           stage="sqc", root_cause="format / template", confidence=conf))
    ts = cmp.get("timestamp_visible") or {}
    missing_ts = [k for k in ("ref", "oc") if not ts.get(k)]
    if missing_ts:
        extra.append(Issue("R9", "Minor", "screenshot_without_timestamp",
                           f"No capture timestamp visible on the {' and '.join('reference' if k == 'ref' else 'competitor' for k in missing_ts)} screenshot",
                           stage="sqc", root_cause="format / template", confidence=conf))
    # Screenshot language and collapsed specs (flagged by the human auditor, 138EU8 / 8H5X7L / 82FITY).
    lang = cmp.get("screenshot_language") or {}
    untranslated = [k for k in ("ref", "oc") if lang.get(k) in ("spanish", "mixed")]
    if untranslated:
        extra.append(Issue("R10", "Minor", "screenshot_not_translated",
                           f"The {' and '.join('reference' if k == 'ref' else 'competitor' for k in untranslated)} "
                           "screenshot is not translated into English", stage="sqc",
                           root_cause="format / template", confidence=conf))
    coll = cmp.get("specs_collapsed") or {}
    collapsed = [k for k in ("ref", "oc") if coll.get(k)]
    if collapsed:
        extra.append(Issue("R11", "Minor", "specs_not_expanded",
                           f"The specifications section on the {' and '.join('reference' if k == 'ref' else 'competitor' for k in collapsed)} "
                           "screenshot is collapsed; expand it before capturing", stage="sqc",
                           root_cause="format / template", confidence=conf))
    _save(session, run, version, "agent", extra)
    return decision


def pending_versions(session) -> list[TaskVersion]:
    """Auditable versions that have no independent decision yet."""
    done = set(session.scalars(select(AuditDecision.alloc_id)))
    q = select(TaskVersion).where(TaskVersion.audit_state != "not_yet_auditable").order_by(TaskVersion.updated_at)
    return [v for v in session.scalars(q) if v.alloc_id not in done]


def run_agent(session, limit: int | None = None, alloc_ids: list[str] | None = None, client=None,
              on_progress=None, redo: bool = False) -> dict:
    """on_progress(done, total, alloc_id) is called after each version, for progress bars.
    redo=True decides again versions that already have a decision (after a prompt or rules change);
    the earlier decisions are kept for history, the newest one is used."""
    run = Run(source_file="agent", rules_version=str(config.rules()["version"]))
    session.add(run)
    session.flush()

    if redo:
        todo = list(session.scalars(select(TaskVersion).where(TaskVersion.audit_state != "not_yet_auditable")
                                    .order_by(TaskVersion.updated_at)))
    else:
        todo = pending_versions(session)
    if alloc_ids:
        todo = [v for v in todo if v.alloc_id in set(alloc_ids)]
    if limit:
        todo = todo[:limit]

    counts = {"decided": 0, "skipped": 0}
    for i, v in enumerate(todo, start=1):
        d = decide_version(session, run, v, client=client)
        counts["decided" if d else "skipped"] += 1
        session.commit()
        if on_progress:
            on_progress(i, len(todo), v.alloc_id)
    run.status, run.summary = "finished", counts
    session.commit()
    return counts
