"""Benchmark: score the agent against human-audited answers, so a prompt or rules change never brings back
an error that was already fixed.

Answer key: a CSV with task_id and correct_answer (match type), plus optional note. The first key is
data/benchmarks/spark_val_2026-11.csv: the 19 SparkVal tasks audited by a human, with the corrections from
the 2 Dec evaluation report (1XZBH9 is an Exact Match: the barcode confirms it).

Two modes:
- live:    compare the newest stored decision of each task with the key (after `agent --redo`);
- rescore: re-apply the current rules engine to the stored model readings, without calling the model.
           Use it after editing rules_engine.py or rules_v3.yaml; it takes a second.
"""
from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path

import pandas as pd
from sqlalchemy import select

from . import config
from .db import AuditDecision, TaskVersion

DEFAULT_KEY = "benchmarks/spark_val_2026-11.csv"


def load_key(path: str | Path | None = None) -> pd.DataFrame:
    p = Path(path) if path else config.DATA_DIR / DEFAULT_KEY
    key = pd.read_csv(p, dtype=str).fillna("")
    missing = {"task_id", "correct_answer"} - set(key.columns)
    if missing:
        raise ValueError(f"Answer key {p} needs columns task_id and correct_answer (missing: {', '.join(missing)})")
    return key


def score(session, key: pd.DataFrame, rescore: bool = False) -> pd.DataFrame:
    from .agent.rules_engine import decide

    latest: dict[str, AuditDecision] = {}
    for d in session.scalars(select(AuditDecision).order_by(AuditDecision.created_at)):
        latest[d.alloc_id] = d
    by_task: dict[str, tuple[TaskVersion, AuditDecision]] = {}
    for alloc_id, d in latest.items():
        v = session.get(TaskVersion, alloc_id)
        if v and v.is_latest:
            by_task[v.task_id] = (v, d)

    rows = []
    for _, k in key.iterrows():
        v, d = by_task.get(k.task_id, (None, None))
        row = {"task_id": k.task_id, "task": k.task_id[-6:], "correct_answer": k.correct_answer,
               "note": k.get("note", "")}
        if d is None:
            rows.append({**row, "agent_answer": None, "result": "not decided"})
            continue
        if rescore:
            cmp = copy.deepcopy(d.comparison or {})
            cmp.setdefault("urls", {"ref": v.task.wrt_link, "oc": v.task.comp_link})
            nd = decide(cmp)
            answer, check, reason, ambiguous = nd.match_type, nd.check_id, nd.explanation, nd.ambiguous
            conf = None
        else:
            answer, check, reason, ambiguous = d.match_type, d.check_id, d.explanation, d.needs_review
            conf = d.confidence
        rows.append({**row, "agent_answer": answer, "check": check, "confidence": conf,
                     "sent_to_human": bool(ambiguous or (conf is not None and conf < 0.6)),
                     "result": "right" if answer == k.correct_answer else "wrong",
                     "agent_reason": reason, "prompt_version": d.prompt_version, "rules_version": d.rules_version})
    return pd.DataFrame(rows)


def summary(df: pd.DataFrame) -> dict:
    decided = df[df.result != "not decided"]
    right = int((decided.result == "right").sum())
    wrong = decided[decided.result == "wrong"]
    return {
        "tasks": len(df), "decided": len(decided), "right": right,
        "accuracy": round(right / len(decided), 3) if len(decided) else None,
        # A wrong answer that was sent to a human costs review time; one that was not becomes a false finding.
        "wrong_sent_to_human": int(wrong.sent_to_human.sum()) if "sent_to_human" in wrong else 0,
        "wrong_unflagged": int((~wrong.sent_to_human).sum()) if "sent_to_human" in wrong else len(wrong),
        "wrong_tasks": wrong.task.tolist(),
    }


def save(df: pd.DataFrame, mode: str) -> Path:
    out = config.DATA_DIR / "exports" / f"benchmark_{mode}_{datetime.now():%Y-%m-%d_%H%M}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)
    return out
