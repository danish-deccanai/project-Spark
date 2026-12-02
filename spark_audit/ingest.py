"""Read a SparkVal export and store tasks, versions and stage submissions.

Idempotent: a row whose alloc_id is already stored is not imported twice, so running the same
export again does not create duplicate tasks or versions.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select

from . import config, normalise as n
from .db import Evidence, Run, StageSubmission, Task, TaskVersion

STAGES = ("ann", "qc", "sqc")


@dataclass
class IngestResult:
    rows_read: int = 0
    versions_new: list[str] = field(default_factory=list)
    versions_existing: list[str] = field(default_factory=list)
    tasks_new: int = 0
    blank_rows: int = 0


def read_rows(path: str | Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _screenshot_url(cell: str, fallback: str) -> str | None:
    try:
        items = json.loads(cell)
        if items and items[0].get("url"):
            return items[0]["url"]
    except (json.JSONDecodeError, TypeError, AttributeError):
        pass
    return n.text(fallback) or None


def _snapshot(cell: str) -> dict | None:
    try:
        return json.loads(cell)
    except (json.JSONDecodeError, TypeError):
        return None


def ingest(session, path: str | Path, run: Run) -> IngestResult:
    rows = read_rows(path)
    res = IngestResult(rows_read=len(rows))
    known_versions = set(session.scalars(select(TaskVersion.alloc_id)))
    known_tasks = {t.task_id: t for t in session.scalars(select(Task))}

    for row in rows:
        alloc_id = n.text(row.get("alloc_id"))
        task_id = n.text(row.get("task_id"))
        if not any(n.text(v) for v in row.values()):
            res.blank_rows += 1
            continue
        if not alloc_id or not task_id:
            # Without IDs the row cannot be tracked.
            continue
        if alloc_id in known_versions:
            res.versions_existing.append(alloc_id)
            continue

        task = known_tasks.get(task_id)
        if task is None:
            name, in_scope = n.retailer(row.get("comp_link"))
            task = Task(
                task_id=task_id,
                item_id=n.text(row.get("item_id")),
                wrt_link=n.text(row.get("wrt_link")),
                comp_link=n.text(row.get("comp_link")),
                comp_id=n.text(row.get("comp_id")),
                comp_listing_id=n.listing_id(row.get("comp_link")),
                retailer=name,
                retailer_in_scope=in_scope,
                first_seen_run=run.id,
            )
            session.add(task)
            known_tasks[task_id] = task
            res.tasks_new += 1

        version = TaskVersion(
            alloc_id=alloc_id,
            task_id=task_id,
            base_alloc_id=n.text(row.get("base_alloc_id")),
            alloc_version=int(n.number(row.get("alloc_version")) or 1),
            data_point_id=n.text(row.get("data_point_id")),
            created_at=n.timestamp(row.get("created_at")),
            updated_at=n.timestamp(row.get("updated_at")),
            sqc_snapshot=_snapshot(row.get("sqc_snapshot", "")),
            raw=row,
            run_id=run.id,
        )
        session.add(version)
        known_versions.add(alloc_id)
        res.versions_new.append(alloc_id)

        for stage in STAGES:
            session.add(StageSubmission(
                alloc_id=alloc_id,
                stage=stage,
                stage_alloc_id=n.text(row.get(f"{stage}_alloc_id")) or None,
                user_id=n.text(row.get(f"{stage}_user_id")) or None,
                user_name=n.text(row.get(f"{stage}_name")) or None,
                user_email=n.text(row.get(f"{stage}_user_email")) or None,
                status=n.text(row.get(f"{stage}_status")).upper() or None,
                time_mins=n.number(row.get(f"{stage}_time_mins")),
                match_type=n.match_type(row.get(f"{stage}_match_type")),
                comment=row.get(f"{stage}_comment") or None,
                note=row.get(f"{stage}_note") or None,
                changed=n.yes_no(row.get(f"{stage}_changed")) if stage != "ann" else None,
                reviewer_comments=row.get(f"{stage}_comments") or None if stage != "ann" else None,
                submitted_at=n.timestamp(row.get(f"{stage}_created_at")),
            ))

        for kind, json_col, url_col in (
            ("reference_screenshot", "sqc_reference_screenshots", "reference_screenshots_url"),
            ("competitor_screenshot", "sqc_competitor_screenshots", "competitor_screenshots_url"),
        ):
            url = _screenshot_url(row.get(json_col, ""), row.get(url_col, ""))
            if url:
                session.add(Evidence(alloc_id=alloc_id, kind=kind, source_url=url, expires_at=n.s3_expiry(url)))

    session.flush()
    _mark_latest(session)
    return res


def _mark_latest(session) -> None:
    """The latest version of each task is the one with the newest updated_at."""
    from datetime import datetime

    def when(v: TaskVersion):
        return (v.updated_at or v.created_at or datetime.min, v.alloc_version)

    versions = session.scalars(select(TaskVersion)).all()
    latest: dict[str, TaskVersion] = {}
    for v in versions:
        cur = latest.get(v.task_id)
        if cur is None or when(v) > when(cur):
            latest[v.task_id] = v
    for v in versions:
        v.is_latest = latest[v.task_id] is v


def rules_version() -> str:
    return str(config.rules()["version"])
