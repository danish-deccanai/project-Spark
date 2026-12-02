"""Import checks: is the export row complete enough to audit?

These check the data, not the rater's work. A blocking failure marks the version
Not Yet Auditable with the reason instead of auditing it on bad data.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .. import config, normalise as n
from ..findings import Issue

REQUIRED_COLUMNS = [
    "task_id", "alloc_id", "base_alloc_id", "alloc_version", "data_point_id", "updated_at",
    "item_id", "wrt_link", "comp_link", "comp_id",
    "ann_user_id", "ann_status", "ann_match_type", "ann_comment", "ann_note",
    "qc_user_id", "qc_status", "qc_match_type", "qc_comment", "qc_note", "qc_changed", "qc_comments",
    "sqc_user_id", "sqc_status", "sqc_match_type", "sqc_comment", "sqc_note", "sqc_changed", "sqc_comments",
    "sqc_reference_screenshots", "sqc_competitor_screenshots", "sqc_snapshot",
]

# Values that must be present for the version to be audited.
REQUIRED_VALUES = [
    "task_id", "alloc_id", "item_id", "wrt_link", "comp_link",
    "ann_match_type", "qc_match_type", "sqc_match_type", "sqc_status", "qc_status",
    "sqc_reference_screenshots", "sqc_competitor_screenshots",
]


def missing_columns(header: list[str]) -> list[str]:
    return [c for c in REQUIRED_COLUMNS if c not in header]


def check_row(row: dict, now: datetime | None = None) -> list[Issue]:
    now = now or datetime.now(timezone.utc)
    rules = config.rules()
    issues: list[Issue] = []

    empty = [c for c in REQUIRED_VALUES if not n.text(row.get(c))]
    if empty:
        issues.append(Issue("IC2", "Info", "missing_value", f"Required values empty: {', '.join(empty)}", blocking=True))

    # IDs agree with links
    if n.text(row.get("item_id")) and n.text(row.get("item_id")) not in n.text(row.get("wrt_link")):
        issues.append(Issue("IC3", "Info", "id_link_mismatch", "item_id does not appear in wrt_link"))
    comp_id, comp_link = n.text(row.get("comp_id")), n.text(row.get("comp_link"))
    if comp_id and comp_id not in comp_link:
        lid = n.listing_id(comp_link)
        hint = f" The link's listing ID is {lid}." if lid else ""
        issues.append(Issue("IC3", "Info", "id_link_mismatch", f"comp_id '{comp_id}' does not appear in comp_link.{hint}"))
    base, ver, alloc = n.text(row.get("base_alloc_id")), n.text(row.get("alloc_version")), n.text(row.get("alloc_id"))
    if base and ver and alloc and alloc != f"{base}_v{ver}":
        issues.append(Issue("IC3", "Info", "id_link_mismatch", "alloc_id is not base_alloc_id + _v + alloc_version"))

    # Screenshots readable and not expired
    for col in ("sqc_reference_screenshots", "sqc_competitor_screenshots"):
        cell = row.get(col) or ""
        if not cell.strip():
            continue
        try:
            url = json.loads(cell)[0]["url"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            issues.append(Issue("IC4", "Info", "screenshot_unreadable", f"{col} is not a readable screenshot list",
                                blocking=True, needs_review=True))
            continue
        exp = n.s3_expiry(url)
        if exp and exp < now:
            # Not blocking here: if the screenshot was already copied, the audit can still run.
            # Evidence collection marks the version Not Yet Auditable when no copy exists.
            issues.append(Issue("IC4", "Info", "screenshot_expired",
                                f"{col} link expired at {exp:%Y-%m-%d %H:%M} UTC"))

    # Enumerations
    valid_types = set(rules["match_types"])
    for stage in ("ann", "qc", "sqc"):
        mt = n.match_type(row.get(f"{stage}_match_type"))
        if mt and mt not in valid_types:
            issues.append(Issue("IC5", "Info", "unknown_value", f"{stage}_match_type '{mt}' is not a known match type",
                                stage=stage, blocking=True))
        status = n.text(row.get(f"{stage}_status")).upper()
        allowed = rules["stage_statuses"][stage]
        if status and status not in allowed:
            issues.append(Issue("IC5", "Info", "unknown_value", f"{stage}_status '{status}' is not one of {allowed}", stage=stage))

    snap = row.get("sqc_snapshot") or ""
    if snap.strip():
        try:
            json.loads(snap)
        except json.JSONDecodeError:
            issues.append(Issue("IC6", "Info", "snapshot_unreadable", "sqc_snapshot is not valid JSON"))

    return issues
