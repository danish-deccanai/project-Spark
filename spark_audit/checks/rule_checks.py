"""Rule checks: deterministic checks on each stage's submitted comment and Note.

They need no model. Severity follows the Audit Specification:
Major = wrong or missing Note, missing screenshot, required field empty.
Minor = Note casing or punctuation, legacy page-problem Note, Incorrect Match comment without WM/OC values.

v3.1 (24/11 calibration, 18/11 instruction, 2 Dec delta): any grammatically correct comment wording is
accepted (no standard-wording check); page problems use the Note "Page Error"; Exact Match Note may be N/A.
These are format findings: they are reported apart from the match-type decision (see report.FORMAT_SOURCES).
"""
from __future__ import annotations

import re

from .. import config, normalise as n
from ..findings import Issue

_WM_OC = re.compile(r"\bWM\b.*\bOC\b|\bOC\b.*\bWM\b", re.IGNORECASE | re.DOTALL)
_OUT_OF_STOCK = re.compile(r"out of stock|unavailab|agotado|exhausted|no disponible", re.IGNORECASE)


def note_keywords(note: str) -> list[str]:
    return [p.strip() for p in re.split(r"[|,/]", n.text(note)) if p.strip()]


def check_stage(stage: str, match_type: str | None, comment: str | None, note: str | None) -> list[Issue]:
    rules = config.rules()
    issues: list[Issue] = []
    mt = match_type or ""
    comment = n.text(comment)
    note_raw = n.text(note)

    # R1 required fields
    if not mt:
        issues.append(Issue("R1", "Major", "required_field_empty", "Match type is empty", stage, "format / template"))
        return issues
    if not comment:
        issues.append(Issue("R1", "Major", "required_field_empty", "Comment is empty", stage, "format / template"))
    if mt != "exact_match" and not note_raw:
        issues.append(Issue("R1", "Major", "required_field_empty",
                            f"Note is empty; {mt} needs a Note keyword", stage, "format / template"))

    # R2 page problems: Note "Page Error" (18/11). Legacy V3 Notes are accepted with a Minor reminder.
    if mt in ("competitor_page_problem", "reference_page_problem"):
        std_n = rules["page_problem_notes"][mt]
        legacy = rules.get("page_problem_legacy_notes", [])
        if note_raw and n.key(note_raw) not in [n.key(s) for s in std_n]:
            if n.key(note_raw) in [n.key(s) for s in legacy]:
                issues.append(Issue("R2", "Minor", "note_format",
                                    f"Note '{note_raw}' is the old wording; use '{std_n[0]}'", stage, "format / template"))
            else:
                issues.append(Issue("R2", "Major", "wrong_note",
                                    f"Note '{note_raw}' should be '{std_n[0]}'", stage, "rule misapplied"))
        return issues

    # R3 Exact Match: Note blank or N/A
    if mt == "exact_match":
        if n.key(note_raw) not in {n.key(x) for x in rules["exact_match_allowed_notes"]}:
            issues.append(Issue("R3", "Major", "wrong_note",
                                f"Exact Match Note should be blank or N/A; found '{note_raw}'", stage, "rule misapplied"))
        return issues

    # R4 Note keywords for Incorrect Match / Not Sure
    if note_raw:
        allowed = {k.lower(): k for k in rules["note_keywords"]}
        for kw in note_keywords(note_raw):
            bare = kw.strip(" .;:")
            if bare != kw and bare.lower() in allowed:
                issues.append(Issue("R4", "Minor", "note_format",
                                    f"Note keyword '{kw}' has extra punctuation; write '{allowed[bare.lower()]}'",
                                    stage, "format / template"))
                continue
            if kw.lower() not in allowed:
                issues.append(Issue("R4", "Major", "wrong_note",
                                    f"Note keyword '{kw}' is not a client keyword", stage, "rule misapplied"))
            elif kw != allowed[kw.lower()]:
                issues.append(Issue("R4", "Minor", "note_casing",
                                    f"Note keyword '{kw}' should be written '{allowed[kw.lower()]}'", stage, "format / template"))

    # R5 Incorrect Match comment names the differing attribute with WM and OC values (any wording)
    if mt == "incorrect_match" and comment and not _WM_OC.search(comment):
        issues.append(Issue("R5", "Minor", "comment_without_attribute",
                            "Incorrect Match comment should name the differing attribute with WM and OC values",
                            stage, "format / template"))
    return issues


def mentions_out_of_stock(comment: str | None) -> bool:
    return bool(_OUT_OF_STOCK.search(comment or ""))
