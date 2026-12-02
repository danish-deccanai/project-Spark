"""Database schema (SQLAlchemy 2.0). SQLite by default; set SPARK_DB_URL for Postgres."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from . import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Run(Base):
    """One pipeline run over one export file."""
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_file: Mapped[str] = mapped_column(String(500))
    rules_version: Mapped[str] = mapped_column(String(50))
    rows_read: Mapped[int] = mapped_column(Integer, default=0)
    versions_new: Mapped[int] = mapped_column(Integer, default=0)
    versions_existing: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="running")
    summary: Mapped[dict | None] = mapped_column(JSON)


class Task(Base):
    """A SparkVal task (task_id). One task can have several versions after rework."""
    __tablename__ = "tasks"
    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(64))
    wrt_link: Mapped[str] = mapped_column(Text)
    comp_link: Mapped[str] = mapped_column(Text)
    comp_id: Mapped[str] = mapped_column(String(128))
    comp_listing_id: Mapped[str | None] = mapped_column(String(128))  # derived from comp_link
    retailer: Mapped[str | None] = mapped_column(String(100))
    retailer_in_scope: Mapped[bool] = mapped_column(Boolean, default=True)
    first_seen_run: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    versions: Mapped[list["TaskVersion"]] = relationship(back_populates="task", order_by="TaskVersion.updated_at")


class TaskVersion(Base):
    """One row of the export: one allocation of a task (alloc_id)."""
    __tablename__ = "task_versions"
    alloc_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), index=True)
    base_alloc_id: Mapped[str] = mapped_column(String(80))
    alloc_version: Mapped[int] = mapped_column(Integer)
    data_point_id: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    is_latest: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Audit state: auditable | not_yet_auditable | audited
    audit_state: Mapped[str] = mapped_column(String(30), default="auditable")
    not_auditable_reason: Mapped[str | None] = mapped_column(Text)
    sqc_snapshot: Mapped[dict | None] = mapped_column(JSON)
    raw: Mapped[dict] = mapped_column(JSON)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    task: Mapped[Task] = relationship(back_populates="versions")
    stages: Mapped[list["StageSubmission"]] = relationship(back_populates="version")
    evidence: Mapped[list["Evidence"]] = relationship(back_populates="version")


class StageSubmission(Base):
    """What one stage (ann, qc, sqc) submitted for a task version."""
    __tablename__ = "stage_submissions"
    __table_args__ = (UniqueConstraint("alloc_id", "stage"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    alloc_id: Mapped[str] = mapped_column(ForeignKey("task_versions.alloc_id"), index=True)
    stage: Mapped[str] = mapped_column(String(5))  # ann | qc | sqc
    stage_alloc_id: Mapped[str | None] = mapped_column(String(80))
    user_id: Mapped[str | None] = mapped_column(String(80))
    user_name: Mapped[str | None] = mapped_column(String(200))
    user_email: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str | None] = mapped_column(String(30))
    time_mins: Mapped[float | None] = mapped_column(Float)
    match_type: Mapped[str | None] = mapped_column(String(40))
    comment: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    changed: Mapped[bool | None] = mapped_column(Boolean)  # qc_changed / sqc_changed
    reviewer_comments: Mapped[str | None] = mapped_column(Text)  # qc_comments / sqc_comments
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    version: Mapped[TaskVersion] = relationship(back_populates="stages")


class Evidence(Base):
    """A screenshot or page capture stored for a task version."""
    __tablename__ = "evidence"
    __table_args__ = (UniqueConstraint("alloc_id", "kind"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    alloc_id: Mapped[str] = mapped_column(ForeignKey("task_versions.alloc_id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # reference_screenshot | competitor_screenshot
    source_url: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    local_path: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64))
    bytes: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | stored | expired | failed
    error: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[TaskVersion] = relationship(back_populates="evidence")


class AuditDecision(Base):
    """The independent (blind) decision for a task version."""
    __tablename__ = "audit_decisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    alloc_id: Mapped[str] = mapped_column(ForeignKey("task_versions.alloc_id"), index=True)
    match_type: Mapped[str | None] = mapped_column(String(40))
    check_id: Mapped[str | None] = mapped_column(String(10))
    deciding_attributes: Mapped[list | None] = mapped_column(JSON)
    comparison: Mapped[dict | None] = mapped_column(JSON)  # extracted attributes and relations
    explanation: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    model: Mapped[str | None] = mapped_column(String(80))
    prompt_version: Mapped[str | None] = mapped_column(String(40))
    rules_version: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StageResult(Base):
    """Per-stage outcome against the audit decision."""
    __tablename__ = "stage_results"
    __table_args__ = (UniqueConstraint("alloc_id", "stage"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    alloc_id: Mapped[str] = mapped_column(ForeignKey("task_versions.alloc_id"), index=True)
    stage: Mapped[str] = mapped_column(String(5))
    submitted_match_type: Mapped[str | None] = mapped_column(String(40))
    audit_match_type: Mapped[str | None] = mapped_column(String(40))
    # correct | error_made | error_missed | error_introduced | error_corrected | pending
    outcome: Mapped[str] = mapped_column(String(30))


class Finding(Base):
    """One error or flag raised by any check."""
    __tablename__ = "findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    alloc_id: Mapped[str] = mapped_column(ForeignKey("task_versions.alloc_id"), index=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    stage: Mapped[str | None] = mapped_column(String(5))  # None = task-level
    source: Mapped[str] = mapped_column(String(20))  # import | rule | agent | comparison
    check_id: Mapped[str] = mapped_column(String(10))
    severity: Mapped[str] = mapped_column(String(20))  # Critical | Major | Minor | Info
    error_type: Mapped[str] = mapped_column(String(80))
    message: Mapped[str] = mapped_column(Text)
    root_cause: Mapped[str | None] = mapped_column(String(60))
    confidence: Mapped[float | None] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviews: Mapped[list["Review"]] = relationship(back_populates="finding", order_by="Review.created_at")
    disputes: Mapped[list["Dispute"]] = relationship(back_populates="finding", order_by="Dispute.created_at")


class Review(Base):
    """A T&Q decision on a finding. The automated finding is never overwritten."""
    __tablename__ = "reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    finding_id: Mapped[int] = mapped_column(ForeignKey("findings.id"), index=True)
    reviewer: Mapped[str] = mapped_column(String(200))
    decision: Mapped[str] = mapped_column(String(20))  # accepted | overridden
    final_severity: Mapped[str | None] = mapped_column(String(20))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finding: Mapped[Finding] = relationship(back_populates="reviews")


class Dispute(Base):
    """Someone (usually QC or SQC) disagrees with a finding (Audit Specification section 8).
    An open dispute sends the finding to the review queue; the T&Q review closes it."""
    __tablename__ = "disputes"
    id: Mapped[int] = mapped_column(primary_key=True)
    finding_id: Mapped[int] = mapped_column(ForeignKey("findings.id"), index=True)
    raised_by: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(30))  # Annotator | QC | SQC | T&Q | Other
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | upheld | rejected
    decided_by: Mapped[str | None] = mapped_column(String(200))
    decision_comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finding: Mapped[Finding] = relationship(back_populates="disputes")


def effective_severity(f: "Finding") -> str | None:
    """Severity after T&Q review: an overridden finding with no new severity no longer counts (None)."""
    if not f.reviews:
        return f.severity
    r = f.reviews[-1]
    if r.final_severity:
        return None if r.final_severity == "No Error" else r.final_severity
    return None if r.decision == "overridden" else f.severity


_engine = None
_Session = None


def engine():
    global _engine
    if _engine is None:
        config.ensure_dirs()
        kw = {}
        if config.DB_URL.startswith("sqlite"):
            from sqlalchemy.pool import NullPool
            kw = {"poolclass": NullPool, "connect_args": {"check_same_thread": False}}
        _engine = create_engine(config.DB_URL, future=True, **kw)
    return _engine


def session():
    global _Session
    if _Session is None:
        Base.metadata.create_all(engine())
        _Session = sessionmaker(bind=engine(), expire_on_commit=False)
    return _Session()


def reset_for_tests(url: str) -> None:
    """Point the module at a fresh database (used by tests)."""
    global _engine, _Session
    _engine = create_engine(url, future=True)
    _Session = None
