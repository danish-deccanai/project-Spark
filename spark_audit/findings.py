"""Small helper so every check reports findings the same way."""
from __future__ import annotations

from dataclasses import dataclass

SEVERITY_WEIGHT = {"Critical": 1.0, "Major": 0.5, "Minor": 0.0, "Info": 0.0}


@dataclass
class Issue:
    check_id: str
    severity: str  # Critical | Major | Minor | Info
    error_type: str
    message: str
    stage: str | None = None
    root_cause: str | None = None
    blocking: bool = False  # True: the version cannot be audited until fixed
    needs_review: bool = False
    confidence: float | None = None
