"""Runs the pipeline steps in order for one export file."""
from __future__ import annotations

import csv
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select

from . import compare, evidence, ingest
from .checks import import_checks, rule_checks
from .db import AuditDecision, Evidence, Finding, Run, StageResult, StageSubmission, TaskVersion
from .findings import Issue


def _save(session, run: Run, version: TaskVersion, source: str, issues: list[Issue]) -> None:
    for i in issues:
        session.add(Finding(
            run_id=run.id, alloc_id=version.alloc_id, task_id=version.task_id, stage=i.stage, source=source,
            check_id=i.check_id, severity=i.severity, error_type=i.error_type, message=i.message,
            root_cause=i.root_cause, confidence=i.confidence,
            needs_review=i.needs_review or i.severity == "Critical",
        ))


def _not_auditable(version: TaskVersion, reason: str) -> None:
    version.audit_state = "not_yet_auditable"
    reasons = [r for r in (version.not_auditable_reason or "").split("; ") if r]
    if reason not in reasons:
        reasons.append(reason)
    version.not_auditable_reason = "; ".join(reasons)


def _stages(session, alloc_id: str) -> dict[str, StageSubmission]:
    return {s.stage: s for s in session.scalars(select(StageSubmission).where(StageSubmission.alloc_id == alloc_id))}


def run_rule_checks(session, run: Run, version: TaskVersion) -> None:
    stages = _stages(session, version.alloc_id)
    for stage, sub in stages.items():
        _save(session, run, version, "rule", rule_checks.check_stage(stage, sub.match_type, sub.comment, sub.note))

    # R6 screenshots present (SQC stage)
    ev = {e.kind: e for e in session.scalars(select(Evidence).where(Evidence.alloc_id == version.alloc_id))}
    for kind in ("reference_screenshot", "competitor_screenshot"):
        if kind not in ev:
            _save(session, run, version, "rule", [Issue("R6", "Major", "missing_screenshot",
                                                        f"No {kind.replace('_', ' ')} in the export", stage="sqc",
                                                        root_cause="format / template", needs_review=True)])


def run_rework_checks(session, run: Run) -> None:
    """R7: a reworked annotation that repeats an answer a reviewer had already changed."""
    versions = session.scalars(select(TaskVersion).order_by(TaskVersion.task_id, TaskVersion.updated_at)).all()
    by_task: dict[str, list[TaskVersion]] = {}
    for v in versions:
        by_task.setdefault(v.task_id, []).append(v)
    for task_versions in by_task.values():
        for earlier, later in zip(task_versions, task_versions[1:]):
            e, l = _stages(session, earlier.alloc_id), _stages(session, later.alloc_id)
            flagged = e.get("sqc") and e["sqc"].match_type != e["ann"].match_type or (
                e.get("qc") and e["qc"].match_type != e["ann"].match_type)
            if not flagged:
                continue
            exists = session.scalar(select(Finding.id).where(Finding.alloc_id == later.alloc_id, Finding.check_id == "R7"))
            if l["ann"].match_type == e["ann"].match_type and not exists:
                _save(session, run, later, "rule", [Issue(
                    "R7", "Major", "rework_not_fixed",
                    f"Rework repeats {l['ann'].match_type}, which a reviewer changed in {earlier.alloc_id}",
                    stage="ann", root_cause="rule misapplied")])


def apply_decision(session, run: Run, version: TaskVersion, decision: AuditDecision) -> None:
    """Stage comparison for a version that has an independent decision."""
    stages = _stages(session, version.alloc_id)
    answers = {k: v.match_type for k, v in stages.items()}
    session.execute(delete(StageResult).where(StageResult.alloc_id == version.alloc_id))
    session.execute(delete(Finding).where(Finding.alloc_id == version.alloc_id, Finding.source == "comparison"))

    if decision.match_type is None or decision.needs_review:
        for stage in compare.ORDER:
            session.add(StageResult(alloc_id=version.alloc_id, stage=stage,
                                    submitted_match_type=answers.get(stage), audit_match_type=decision.match_type,
                                    outcome="pending"))
        _save(session, run, version, "comparison", [Issue(
            decision.check_id or "AG", "Info", "need_human_review",
            decision.explanation or "The audit could not make a confident call", needs_review=True,
            confidence=decision.confidence)])
        version.audit_state = "audited"
        return

    outcomes = compare.stage_outcomes(decision.match_type, answers)
    for stage, outcome in outcomes.items():
        session.add(StageResult(alloc_id=version.alloc_id, stage=stage, submitted_match_type=answers.get(stage),
                                audit_match_type=decision.match_type, outcome=outcome))
    issues = compare.outcome_issues(decision.match_type, answers, outcomes, decision.check_id or "AG",
                                    decision.explanation or "")
    for i in issues:
        i.confidence = decision.confidence
    _save(session, run, version, "comparison", issues)
    version.audit_state = "audited"


def run_file(session, path: str | Path, download: bool = True, recheck: bool = False) -> Run:
    path = Path(path)
    run = Run(source_file=str(path), rules_version=ingest.rules_version())
    session.add(run)
    session.flush()

    with open(path, encoding="utf-8-sig", newline="") as fh:
        header = next(csv.reader(fh))
    missing = import_checks.missing_columns(header)
    if missing:
        run.status = "failed"
        run.summary = {"error": f"Export is missing required columns: {', '.join(missing)}"}
        run.finished_at = datetime.now(timezone.utc)
        session.commit()
        return run

    result = ingest.ingest(session, path, run)
    run.rows_read = result.rows_read
    run.versions_new = len(result.versions_new)
    run.versions_existing = len(result.versions_existing)

    targets = list(result.versions_new)
    if recheck:
        targets = list(session.scalars(select(TaskVersion.alloc_id)))
        session.execute(delete(Finding).where(Finding.source.in_(["import", "rule"])))
        for v in session.scalars(select(TaskVersion)):
            v.audit_state, v.not_auditable_reason = "auditable", None

    # Import checks
    for alloc_id in targets:
        version = session.get(TaskVersion, alloc_id)
        issues = import_checks.check_row(version.raw)
        _save(session, run, version, "import", issues)
        for i in issues:
            if i.blocking:
                _not_auditable(version, i.message)

    # Evidence collection. A screenshot that could not be copied blocks the audit and goes to human review.
    ev_counts = evidence.collect(session, targets) if download else {}
    for alloc_id in targets:
        version = session.get(TaskVersion, alloc_id)
        for ev in session.scalars(select(Evidence).where(Evidence.alloc_id == alloc_id)):
            if ev.status in ("expired", "failed"):
                what = ev.kind.replace("_", " ")
                _not_auditable(version, f"{what} not available: {ev.error}")
                already = session.scalar(select(Finding.id).where(
                    Finding.alloc_id == alloc_id, Finding.check_id == "EV1", Finding.message.contains(what)))
                if not already:
                    _save(session, run, version, "import", [Issue(
                        "EV1", "Info", "capture_failed",
                        f"The {what} could not be copied ({ev.status}): {ev.error}. Re-capture it or skip the task.",
                        stage="sqc", needs_review=True)])

    # Rule checks
    for alloc_id in targets:
        run_rule_checks(session, run, session.get(TaskVersion, alloc_id))
    run_rework_checks(session, run)

    # Stage comparison for versions that already have a decision (e.g. a re-run after the agent step)
    for alloc_id in targets:
        version = session.get(TaskVersion, alloc_id)
        decision = session.scalar(select(AuditDecision).where(AuditDecision.alloc_id == alloc_id)
                                  .order_by(AuditDecision.created_at.desc()))
        if decision:
            apply_decision(session, run, version, decision)

    sev = Counter(f.severity for f in session.scalars(select(Finding).where(Finding.run_id == run.id)))
    run.summary = {"evidence": ev_counts, "findings_by_severity": dict(sev), "tasks_new": result.tasks_new,
                   "blank_rows": result.blank_rows,
                   "rows_with_data": result.rows_read - result.blank_rows}
    run.status = "finished"
    run.finished_at = datetime.now(timezone.utc)
    session.commit()
    return run


def refetch_screenshots(session) -> dict:
    """Retry screenshots that expired or failed (uses S3 when configured). Versions whose screenshots are all
    stored afterwards become auditable again, and their 'capture failed' items leave the review queue."""
    from .db import Review

    blocked = [v.alloc_id for v in session.scalars(select(TaskVersion).where(TaskVersion.audit_state == "not_yet_auditable"))]
    counts = evidence.collect(session, blocked)
    fixed = 0
    for alloc_id in blocked:
        version = session.get(TaskVersion, alloc_id)
        evs = list(session.scalars(select(Evidence).where(Evidence.alloc_id == alloc_id)))
        if evs and all(e.status == "stored" for e in evs):
            reasons = [r for r in (version.not_auditable_reason or "").split("; ")
                       if r and "not available" not in r]
            version.not_auditable_reason = "; ".join(reasons) or None
            if not reasons:
                version.audit_state = "auditable"
                fixed += 1
            for f in session.scalars(select(Finding).where(Finding.alloc_id == alloc_id, Finding.check_id == "EV1")):
                if not f.reviews:
                    session.add(Review(finding_id=f.id, reviewer="System", decision="accepted",
                                       comment="Resolved: screenshot fetched again" + (" from S3" if counts.get("from_s3") else "")))
    session.commit()
    return {**counts, "versions_now_auditable": fixed, "versions_checked": len(blocked)}


def recheck_rules(session) -> dict:
    """Re-run the rule checks (R1-R7) on every stored version with the current rules file, e.g. after the
    format rules changed. Earlier rule findings are replaced; agent and comparison findings are kept."""
    run = Run(source_file="recheck-rules", rules_version=ingest.rules_version())
    session.add(run)
    session.flush()
    before = Counter(f.check_id for f in session.scalars(select(Finding).where(Finding.source == "rule")))
    session.execute(delete(Finding).where(Finding.source == "rule"))
    for version in session.scalars(select(TaskVersion)):
        run_rule_checks(session, run, version)
    run_rework_checks(session, run)
    after = Counter(f.check_id for f in session.scalars(select(Finding).where(Finding.source == "rule")))
    run.status, run.summary = "finished", {"before": dict(before), "after": dict(after)}
    run.finished_at = datetime.now(timezone.utc)
    session.commit()
    return run.summary
