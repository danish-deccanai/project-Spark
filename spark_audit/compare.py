"""Stage comparison: each stage's answer against the audit answer and the previous stage."""
from __future__ import annotations

from .findings import Issue

ORDER = ("ann", "qc", "sqc")


def stage_outcomes(audit: str | None, answers: dict[str, str | None]) -> dict[str, str]:
    """Return outcome per stage: correct, error_made, error_missed, error_introduced, error_corrected, pending."""
    out: dict[str, str] = {}
    prev_ok: bool | None = None
    for stage in ORDER:
        ans = answers.get(stage)
        if audit is None or ans is None:
            out[stage] = "pending"
            continue
        ok = ans == audit
        if stage == "ann" or prev_ok is None:
            out[stage] = "correct" if ok else "error_made"
        elif prev_ok and ok:
            out[stage] = "correct"
        elif prev_ok and not ok:
            out[stage] = "error_introduced"
        elif not prev_ok and ok:
            out[stage] = "error_corrected"
        else:
            out[stage] = "error_missed"
        prev_ok = ok
    return out


def outcome_issues(audit: str, answers: dict[str, str | None], outcomes: dict[str, str],
                   check_id: str, explanation: str) -> list[Issue]:
    """Findings for wrong match types. Critical where the error is made or introduced;
    Major where a reviewer approved it (Audit Specification: 'QC approved a Critical error')."""
    issues: list[Issue] = []
    for stage in ORDER:
        o = outcomes.get(stage)
        ans = answers.get(stage)
        if o in ("error_made", "error_introduced"):
            issues.append(Issue(check_id, "Critical", "wrong_match_type",
                                f"{stage.upper()} answered {ans}; audit expects {audit}. {explanation}",
                                stage=stage, root_cause="rule misapplied"))
        elif o == "error_missed":
            issues.append(Issue(check_id, "Major", "approved_critical_error",
                                f"{stage.upper()} kept {ans}; audit expects {audit}. {explanation}",
                                stage=stage, root_cause="rule misapplied"))
    return issues


def trail(answers: dict[str, str | None]) -> list[str]:
    """Plain description of how the answer moved between stages (no audit answer needed)."""
    steps = []
    for a, b in (("ann", "qc"), ("qc", "sqc")):
        if answers.get(a) != answers.get(b):
            steps.append(f"{b.upper()} changed {answers.get(a)} to {answers.get(b)}")
    return steps
