"""Audit output for a set of tasks: one row per task (latest version), plus every finding."""
from __future__ import annotations

import pandas as pd
from sqlalchemy import select

from .db import AuditDecision, Evidence, Finding, StageResult, StageSubmission, Task, TaskVersion, effective_severity
from .review import queue_reason

SEV_RANK = {"Critical": 0, "Major": 1, "Minor": 2, "Info": 3}
STAGES = ("ann", "qc", "sqc")
# Decision findings: a stage's match type differs from the audit decision. Everything else (Note and comment
# format, screenshots, import problems) is reported apart, so a wording issue never shows as the task result.
DECISION_SOURCES = {"comparison"}


def is_decision(f: Finding) -> bool:
    return f.source in DECISION_SOURCES


def _worst(sevs) -> str:
    sevs = [x for x in sevs if x and x != "Info"]
    return min(sevs, key=SEV_RANK.get) if sevs else "No Error"


def _screenshot_key(ev: Evidence | None) -> str | None:
    """Storage key of a screenshot (bucket/key): stays valid after the pre-signed link expires."""
    from .evidence import _s3_location

    if ev is None:
        return None
    loc = _s3_location(ev.source_url or "")
    return f"{loc[0]}/{loc[1]}" if loc else None


def task_ids_in_file(path) -> list[str]:
    import csv

    with open(path, encoding="utf-8-sig", newline="") as fh:
        return sorted({(r.get("task_id") or "").strip() for r in csv.DictReader(fh)} - {""})


def build(session, task_ids: list[str] | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (tasks, findings) for the latest version of each task."""
    q = select(TaskVersion).where(TaskVersion.is_latest)
    if task_ids is not None:
        q = q.where(TaskVersion.task_id.in_(task_ids))
    versions = session.scalars(q.order_by(TaskVersion.task_id)).all()
    alloc_ids = [v.alloc_id for v in versions]

    stages: dict[str, dict[str, StageSubmission]] = {}
    for s in session.scalars(select(StageSubmission).where(StageSubmission.alloc_id.in_(alloc_ids))):
        stages.setdefault(s.alloc_id, {})[s.stage] = s
    outcomes: dict[str, dict[str, str]] = {}
    for r in session.scalars(select(StageResult).where(StageResult.alloc_id.in_(alloc_ids))):
        outcomes.setdefault(r.alloc_id, {})[r.stage] = r.outcome
    decisions: dict[str, AuditDecision] = {}
    for d in session.scalars(select(AuditDecision).where(AuditDecision.alloc_id.in_(alloc_ids))
                             .order_by(AuditDecision.created_at)):
        decisions[d.alloc_id] = d
    findings = session.scalars(select(Finding).where(Finding.alloc_id.in_(alloc_ids))
                               .order_by(Finding.alloc_id, Finding.id)).all()
    by_version: dict[str, list[Finding]] = {}
    for f in findings:
        by_version.setdefault(f.alloc_id, []).append(f)

    rows = []
    for v in versions:
        t: Task = v.task
        d = decisions.get(v.alloc_id)
        fs = by_version.get(v.alloc_id, [])
        # Severity after T&Q review: overridden findings no longer count.
        sev = {f.id: effective_severity(f) for f in fs}
        counted = [f for f in fs if sev[f.id] not in (None, "Info")]
        worst = _worst(sev[f.id] for f in fs if is_decision(f))
        if v.audit_state == "not_yet_auditable":
            status = "Not Yet Auditable"
        elif d is None:
            status = "Waiting for decision"
        elif d.needs_review or d.match_type is None:
            status = "Need Human Review"
        else:
            status = "Audited"
        row = {
            "task_id": t.task_id, "alloc_id": v.alloc_id, "version": v.alloc_version, "item_id": t.item_id,
            "retailer": t.retailer, "audit_status": status,
            "result": worst,
            "format_result": _worst(sev[f.id] for f in fs if not is_decision(f)),
            "audit_match_type": d.match_type if d else None,
            "decided_by_check": d.check_id if d else None,
            "confidence": round(d.confidence, 2) if d and d.confidence is not None else None,
            "audit_reason": d.explanation if d else None,
        }
        for st in STAGES:
            sub = stages.get(v.alloc_id, {}).get(st)
            row[f"{st}_answer"] = sub.match_type if sub else None
            row[f"{st}_outcome"] = outcomes.get(v.alloc_id, {}).get(st, "pending")
        row.update({
            "critical": sum(sev[f.id] == "Critical" for f in fs),
            "major": sum(sev[f.id] == "Major" for f in fs),
            "minor": sum(sev[f.id] == "Minor" for f in fs),
            "needs_review": any(queue_reason(f) for f in fs) or status == "Need Human Review",
            "findings": " | ".join(f"[{sev[f.id]} {f.check_id}{' ' + f.stage.upper() if f.stage else ''}] {f.message}"
                                   for f in sorted(counted, key=lambda f: SEV_RANK[sev[f.id]])),
            "not_auditable_reason": v.not_auditable_reason,
            "wrt_link": t.wrt_link, "comp_link": t.comp_link,
        })
        rows.append(row)

    task_df = pd.DataFrame(rows)
    finding_df = pd.DataFrame([{
        "task_id": f.task_id, "alloc_id": f.alloc_id, "stage": f.stage, "severity": f.severity,
        "check_id": f.check_id, "error_type": f.error_type, "message": f.message, "root_cause": f.root_cause,
        "confidence": f.confidence, "needs_review": f.needs_review, "source": f.source,
    } for f in findings], columns=["task_id", "alloc_id", "stage", "severity", "check_id", "error_type", "message",
                                   "root_cause", "confidence", "needs_review", "source"])
    return task_df, finding_df


# ---------------------------------------------------------------------------------------------------
# Full export: every input-sheet column, followed by the audit result columns (prefixed "audit_").

AUDIT_COLUMNS = [
    # Where the task stands
    "audit_status", "audit_not_auditable_reason",
    # The agent's independent decision
    "audit_match_type", "audit_expected_note", "audit_decided_by_check", "audit_confidence", "audit_reason",
    "audit_confidence_reasons", "audit_evidence",
    "audit_competitor_page", "audit_out_of_stock", "audit_images_match", "audit_timestamp_visible",
    "audit_screenshot_language",
    # Each stage compared with the decision
    "audit_ann_outcome", "audit_qc_outcome", "audit_sqc_outcome",
    # Findings, after T&Q review
    # audit_result and the stage severities count only match-type errors; format findings are separate
    "audit_result", "audit_ann_severity", "audit_qc_severity", "audit_sqc_severity",
    "audit_format_result", "audit_format_findings",
    "audit_critical", "audit_major", "audit_minor", "audit_findings", "audit_root_causes",
    # Human review and disputes
    "audit_needs_review", "audit_review_reasons", "audit_reviews", "audit_disputes",
    # Traceability
    "audit_reference_screenshot_key", "audit_competitor_screenshot_key",
    "audit_model", "audit_prompt_version", "audit_rules_version", "audit_decided_at", "audit_is_latest_version",
]


def full_export(session, latest_only: bool = True, task_ids: list[str] | None = None) -> tuple[pd.DataFrame, list[str]]:
    """One row per input row (task version). Returns (table, input_columns)."""
    from .agent.rules_engine import Decision

    q = select(TaskVersion)
    if latest_only:
        q = q.where(TaskVersion.is_latest)
    if task_ids is not None:
        q = q.where(TaskVersion.task_id.in_(task_ids))
    versions = session.scalars(q.order_by(TaskVersion.task_id, TaskVersion.updated_at)).all()
    alloc_ids = [v.alloc_id for v in versions]

    input_cols: list[str] = []
    for v in versions:
        for c in (v.raw or {}):
            if c not in input_cols:
                input_cols.append(c)

    outcomes: dict[str, dict[str, str]] = {}
    for r in session.scalars(select(StageResult).where(StageResult.alloc_id.in_(alloc_ids))):
        outcomes.setdefault(r.alloc_id, {})[r.stage] = r.outcome
    decisions: dict[str, AuditDecision] = {}
    for d in session.scalars(select(AuditDecision).where(AuditDecision.alloc_id.in_(alloc_ids))
                             .order_by(AuditDecision.created_at)):
        decisions[d.alloc_id] = d
    by_version: dict[str, list[Finding]] = {}
    for f in session.scalars(select(Finding).where(Finding.alloc_id.in_(alloc_ids)).order_by(Finding.id)):
        by_version.setdefault(f.alloc_id, []).append(f)

    worst = _worst
    shots: dict[str, dict[str, Evidence]] = {}
    for ev in session.scalars(select(Evidence).where(Evidence.alloc_id.in_(alloc_ids))):
        shots.setdefault(ev.alloc_id, {})[ev.kind] = ev

    yn = lambda b: None if b is None else ("Yes" if b else "No")  # noqa: E731
    rows = []
    for v in versions:
        d = decisions.get(v.alloc_id)
        fs = by_version.get(v.alloc_id, [])
        sev = {f.id: effective_severity(f) for f in fs}
        counted = [f for f in fs if sev[f.id] not in (None, "Info")]
        c = (d.comparison or {}) if d else {}
        oos, ts, lang = c.get("out_of_stock") or {}, c.get("timestamp_visible") or {}, c.get("screenshot_language") or {}
        if v.audit_state == "not_yet_auditable":
            status = "Not Yet Auditable"
        elif d is None:
            status = "Waiting for decision"
        elif d.needs_review or d.match_type is None:
            status = "Need Human Review"
        else:
            status = "Audited"
        reasons = sorted({r for r in (queue_reason(f) for f in fs) if r})
        row = {col: (v.raw or {}).get(col, "") for col in input_cols}
        row.update({
            "audit_status": status,
            "audit_not_auditable_reason": v.not_auditable_reason,
            "audit_match_type": d.match_type if d else None,
            "audit_expected_note": (Decision(d.match_type, d.check_id or "", d.deciding_attributes or []).expected_note
                                    if d else None),
            "audit_decided_by_check": d.check_id if d else None,
            "audit_confidence": round(d.confidence, 2) if d and d.confidence is not None else None,
            "audit_reason": d.explanation if d else None,
            "audit_confidence_reasons": "; ".join(c.get("confidence_reasons") or []) or None,
            "audit_evidence": "; ".join(c.get("evidence") or []) or None,
            "audit_competitor_page": c.get("competitor_page"),
            "audit_out_of_stock": ("WM " + (yn(oos.get("ref")) or "-") + ", OC " + (yn(oos.get("oc")) or "-")) if oos else None,
            "audit_images_match": yn(c.get("images_match")) if c else None,
            "audit_timestamp_visible": ("WM " + (yn(ts.get("ref")) or "-") + ", OC " + (yn(ts.get("oc")) or "-")) if ts else None,
            "audit_screenshot_language": ("WM " + (lang.get("ref") or "-") + ", OC " + (lang.get("oc") or "-")) if lang else None,
            "audit_ann_outcome": outcomes.get(v.alloc_id, {}).get("ann", "pending"),
            "audit_qc_outcome": outcomes.get(v.alloc_id, {}).get("qc", "pending"),
            "audit_sqc_outcome": outcomes.get(v.alloc_id, {}).get("sqc", "pending"),
            "audit_result": worst(sev[f.id] for f in fs if is_decision(f)),
            "audit_ann_severity": worst(sev[f.id] for f in fs if f.stage == "ann" and is_decision(f)),
            "audit_qc_severity": worst(sev[f.id] for f in fs if f.stage == "qc" and is_decision(f)),
            "audit_sqc_severity": worst(sev[f.id] for f in fs if f.stage == "sqc" and is_decision(f)),
            "audit_format_result": worst(sev[f.id] for f in fs if not is_decision(f)),
            "audit_format_findings": " | ".join(
                f"[{sev[f.id]} {f.check_id}{' ' + f.stage.upper() if f.stage else ''}] {f.message}"
                for f in sorted(counted, key=lambda f: SEV_RANK[sev[f.id]]) if not is_decision(f)),
            "audit_critical": sum(sev[f.id] == "Critical" for f in fs),
            "audit_major": sum(sev[f.id] == "Major" for f in fs),
            "audit_minor": sum(sev[f.id] == "Minor" for f in fs),
            "audit_findings": " | ".join(
                f"[{sev[f.id]} {f.check_id}{' ' + f.stage.upper() if f.stage else ''}] {f.message}"
                for f in sorted(counted, key=lambda f: SEV_RANK[sev[f.id]])),
            "audit_root_causes": ", ".join(sorted({f.root_cause for f in counted if f.root_cause})),
            "audit_needs_review": "Yes" if reasons or status == "Need Human Review" else "No",
            "audit_review_reasons": ", ".join(reasons),
            "audit_reviews": " | ".join(
                f"#{f.id} {r.decision} by {r.reviewer}" + (f" -> {r.final_severity}" if r.final_severity else "")
                + (f" ({r.comment})" if r.comment else "")
                for f in fs for r in f.reviews),
            "audit_disputes": " | ".join(
                f"#{f.id} {dp.status}, raised by {dp.raised_by} ({dp.role}): {dp.reason}"
                for f in fs for dp in f.disputes),
            "audit_reference_screenshot_key": _screenshot_key(shots.get(v.alloc_id, {}).get("reference_screenshot")),
            "audit_competitor_screenshot_key": _screenshot_key(shots.get(v.alloc_id, {}).get("competitor_screenshot")),
            "audit_model": d.model if d else None,
            "audit_prompt_version": d.prompt_version if d else None,
            "audit_rules_version": d.rules_version if d else None,
            "audit_decided_at": d.created_at.strftime("%Y-%m-%d %H:%M") if d else None,
            "audit_is_latest_version": "Yes" if v.is_latest else "No",
        })
        rows.append(row)
    return pd.DataFrame(rows, columns=input_cols + AUDIT_COLUMNS), input_cols
