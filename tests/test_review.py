"""Review queue: failed screenshot captures and disputes."""
import pytest
from sqlalchemy import select

from spark_audit import db, pipeline, report, review
from spark_audit.db import Evidence, Finding, TaskVersion
from test_pipeline import export  # noqa: F401  (fixture)


def test_failed_capture_goes_to_review_queue(export, monkeypatch):  # noqa: F811
    def fail(url, dest, timeout=60):
        raise RuntimeError("403 Forbidden: link expired")

    monkeypatch.setattr("spark_audit.evidence._fetch", fail)
    s = db.session()
    pipeline.run_file(s, export, download=True)

    t1 = s.scalar(select(TaskVersion).where(TaskVersion.alloc_id == "alloc_T1_v1"))
    assert t1.audit_state == "not_yet_auditable" and "not available" in t1.not_auditable_reason
    ev1 = s.scalars(select(Finding).where(Finding.alloc_id == "alloc_T1_v1", Finding.check_id == "EV1")).all()
    assert len(ev1) == 2  # reference and competitor
    items = [i for i in review.queue(s) if i.finding.alloc_id == "alloc_T1_v1"]
    assert {i.reason for i in items} == {"Screenshot capture failed"}

    # Running the same file again does not add the capture failure twice
    pipeline.run_file(s, export, download=True)
    assert len(s.scalars(select(Finding).where(Finding.alloc_id == "alloc_T1_v1", Finding.check_id == "EV1")).all()) == 2

    # Reviewing it takes it out of the queue
    review.save_review(s, ev1[0].id, "T&Q Reviewer", "accepted", None, "Re-capture requested")
    assert ev1[0].id not in {i.finding.id for i in review.queue(s)}


def test_dispute_sends_any_finding_to_queue_and_review_closes_it(export):  # noqa: F811
    s = db.session()
    pipeline.run_file(s, export, download=False)
    # A Major rule finding is not in the queue on its own
    r7 = s.scalar(select(Finding).where(Finding.check_id == "R7"))
    assert r7.severity == "Major" and review.queue_reason(r7) is None

    with pytest.raises(ValueError):
        review.raise_dispute(s, r7.id, "", "QC", "no name")
    review.raise_dispute(s, r7.id, "QC Two", "QC", "The rework changed the comment; the answer was right.")
    assert review.queue_reason(r7) == "Disputed"
    with pytest.raises(ValueError):
        review.raise_dispute(s, r7.id, "QC Two", "QC", "second open dispute")

    # Uphold: finding is wrong, so it stops counting in the task's results
    tasks_before, _ = report.build(s, ["T3"])
    assert tasks_before.iloc[0].major >= 1
    review.save_review(s, r7.id, "T&Q Reviewer", "overridden", None, "Agreed, rework was fine.")
    assert r7.disputes[-1].status == "upheld" and r7.disputes[-1].decided_by == "T&Q Reviewer"
    assert review.queue_reason(r7) is None
    tasks_after, _ = report.build(s, ["T3"])
    assert tasks_after.iloc[0].major == tasks_before.iloc[0].major - 1


def test_rejected_dispute_keeps_finding(export):  # noqa: F811
    s = db.session()
    pipeline.run_file(s, export, download=False)
    r7 = s.scalar(select(Finding).where(Finding.check_id == "R7"))
    review.raise_dispute(s, r7.id, "SQC Three", "SQC", "Disagree")
    review.save_review(s, r7.id, "T&Q Reviewer", "accepted", None, "Rule applies.")
    assert r7.disputes[-1].status == "rejected"
    assert db.effective_severity(r7) == "Major"
