"""Review queue and disputes.

A finding is in the review queue when either:
- the system flagged it (needs_review: Critical, low-confidence or unsettled decision, failed agent read,
  failed screenshot capture, missing screenshot) and nobody has reviewed it yet, or
- someone raised a dispute on it that T&Q has not decided yet (any severity).

A T&Q review never changes the automated finding; it is stored next to it. Reviewing a disputed finding
also closes the dispute: "accepted" (the finding stands) rejects the dispute, "overridden" upholds it.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from .db import Dispute, Finding, Review, utcnow

ROLES = ["QC", "SQC", "Annotator", "T&Q", "Other"]


@dataclass
class QueueItem:
    finding: Finding
    reason: str  # why it is in the queue


def queue_reason(f: Finding) -> str | None:
    open_dispute = next((d for d in f.disputes if d.status == "open"), None)
    if open_dispute:
        return "Disputed"
    if not f.needs_review or f.reviews:
        return None
    if f.error_type in ("capture_failed", "missing_screenshot", "screenshot_unreadable"):
        return "Screenshot capture failed"
    if f.error_type == "extraction_failed":
        return "Agent could not decide"
    if f.error_type == "need_human_review":
        return "Low-confidence or unsettled decision"
    if f.severity == "Critical":
        return "Critical finding"
    return "Flagged for review"


def queue(session) -> list[QueueItem]:
    items = []
    for f in session.scalars(select(Finding).order_by(Finding.id)):
        reason = queue_reason(f)
        if reason:
            items.append(QueueItem(f, reason))
    return items


def raise_dispute(session, finding_id: int, raised_by: str, role: str, reason: str) -> Dispute:
    if not raised_by.strip() or not reason.strip():
        raise ValueError("A dispute needs the name of the person raising it and a reason.")
    f = session.get(Finding, finding_id)
    if f is None:
        raise ValueError(f"Finding {finding_id} does not exist.")
    if any(d.status == "open" for d in f.disputes):
        raise ValueError("This finding already has an open dispute.")
    d = Dispute(finding_id=finding_id, raised_by=raised_by.strip(), role=role, reason=reason.strip())
    session.add(d)
    session.commit()
    session.refresh(f)
    return d


def save_review(session, finding_id: int, reviewer: str, decision: str, final_severity: str | None,
                comment: str | None) -> Review:
    """decision: 'accepted' (the finding is right) or 'overridden' (the finding is wrong)."""
    if not reviewer.strip():
        raise ValueError("Enter the reviewer's name.")
    if decision not in ("accepted", "overridden"):
        raise ValueError("Decision must be 'accepted' or 'overridden'.")
    r = Review(finding_id=finding_id, reviewer=reviewer.strip(), decision=decision,
               final_severity=final_severity or None, comment=comment or None)
    session.add(r)
    session.flush()
    f = session.get(Finding, finding_id)
    session.refresh(f)
    for d in f.disputes:
        if d.status == "open":
            d.status = "rejected" if decision == "accepted" else "upheld"
            d.decided_by, d.decision_comment, d.decided_at = reviewer.strip(), comment or None, utcnow()
    session.commit()
    session.refresh(f)
    return r
