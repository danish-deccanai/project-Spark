"""Copy export screenshots to local storage before their pre-signed links expire."""
from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from datetime import datetime, timezone
from pathlib import Path

import requests
from sqlalchemy import select

from . import config
from .db import Evidence, TaskVersion


def _fetch(url: str, dest: Path, timeout: int = 60) -> tuple[str, int]:
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    data = resp.content
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return hashlib.sha256(data).hexdigest(), len(data)


def s3_available() -> bool:
    """S3 credentials in .env (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY): fetch even after links expire."""
    return bool(os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"))


def _s3_location(url: str) -> tuple[str, str] | None:
    """Bucket and key of a URL like https://<bucket>.s3.<region>.amazonaws.com/<key>?..."""
    u = urlparse(url)
    if ".s3." not in u.netloc or not u.netloc.endswith("amazonaws.com"):
        return None
    return u.netloc.split(".s3.")[0], u.path.lstrip("/")


def _fetch_s3(url: str, dest: Path) -> tuple[str, int]:
    import boto3

    loc = _s3_location(url)
    if loc is None:
        raise ValueError("Not an S3 link")
    data = boto3.client("s3").get_object(Bucket=loc[0], Key=loc[1])["Body"].read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return hashlib.sha256(data).hexdigest(), len(data)


def collect(session, alloc_ids: list[str] | None = None, workers: int = 8) -> dict[str, int]:
    """Download every pending screenshot (optionally only for the given versions).
    With S3 credentials, expired or failed links are fetched straight from S3 instead."""
    use_s3 = s3_available()
    statuses = ["pending", "failed"] + (["expired"] if use_s3 else [])
    q = select(Evidence).where(Evidence.status.in_(statuses))
    if alloc_ids is not None:
        q = q.where(Evidence.alloc_id.in_(alloc_ids))
    items = session.scalars(q).all()
    now = datetime.now(timezone.utc)
    counts = {"stored": 0, "expired": 0, "failed": 0, "from_s3": 0}

    todo = []
    for ev in items:
        exp = ev.expires_at
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp and exp < now and not (use_s3 and _s3_location(ev.source_url)):
            ev.status, ev.error = "expired", f"Link expired at {exp:%Y-%m-%d %H:%M} UTC before it was copied"
            counts["expired"] += 1
            continue
        version = session.get(TaskVersion, ev.alloc_id)
        dest = config.EVIDENCE_DIR / version.task_id / f"{ev.alloc_id}_{ev.kind}.png"
        todo.append((ev, dest))

    def work(item):
        ev, dest = item
        exp = ev.expires_at
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        link_ok = not (exp and exp < now)
        err = None
        if link_ok:
            try:
                return ev, dest, (*_fetch(ev.source_url, dest), "link"), None
            except Exception as exc:  # noqa: BLE001
                err = str(exc)[:300]
        if use_s3 and _s3_location(ev.source_url):
            try:
                return ev, dest, (*_fetch_s3(ev.source_url, dest), "s3"), None
            except Exception as exc:  # noqa: BLE001
                err = (err + " | " if err else "") + f"S3: {str(exc)[:300]}"
        return ev, dest, None, err or "No way to fetch this screenshot"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for ev, dest, result, err in pool.map(work, todo):
            ev.fetched_at = datetime.now(timezone.utc)
            if err:
                ev.status, ev.error = "failed", err
                counts["failed"] += 1
            else:
                ev.sha256, ev.bytes, how = result
                ev.local_path = str(dest)
                ev.status, ev.error = "stored", None
                counts["stored"] += 1
                counts["from_s3"] += how == "s3"
    session.flush()
    return counts
