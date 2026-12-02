"""Command line: python -m spark_audit <command>

  run FILE [--no-download] [--recheck]   import an export and run checks
  agent [--limit N] [--alloc ID] [--redo] independent decision with the vision model, then stage comparison
  recheck-rules                          re-run the rule checks on stored versions with the current rules
  benchmark [--key CSV] [--rescore]      score the agent against human-audited answers
  status                                 print counts from the database
"""
from __future__ import annotations

import argparse
import json
from collections import Counter

from sqlalchemy import func, select

from . import db, pipeline
from .db import Evidence, Finding, Run, Task, TaskVersion


def cmd_run(args) -> None:
    s = db.session()
    run = pipeline.run_file(s, args.file, download=not args.no_download, recheck=args.recheck)
    print(f"Run {run.id}: {run.status}")
    print(f"  rows read: {run.rows_read}, new versions: {run.versions_new}, already imported: {run.versions_existing}")
    print(f"  summary: {json.dumps(run.summary, default=str)}")


def cmd_agent(args) -> None:
    from .agent.run import run_agent

    s = db.session()
    def progress(done, total, alloc_id):
        print(f"  {done}/{total} {alloc_id}", flush=True)

    counts = run_agent(s, limit=args.limit, alloc_ids=args.alloc or None, redo=args.redo, on_progress=progress)
    print(f"Independent decisions: {counts}")


def cmd_recheck_rules(_args) -> None:
    with db.session() as s:
        print(json.dumps(pipeline.recheck_rules(s), indent=2))


def cmd_benchmark(args) -> None:
    from . import benchmark

    key = benchmark.load_key(args.key)
    with db.session() as s:
        df = benchmark.score(s, key, rescore=args.rescore)
    mode = "rescore" if args.rescore else "live"
    print(json.dumps(benchmark.summary(df), indent=2))
    cols = ["task", "correct_answer", "agent_answer", "check", "confidence", "sent_to_human", "result"]
    print(df[[c for c in cols if c in df]].to_string(index=False))
    print(f"saved: {benchmark.save(df, mode)}")


def cmd_refetch(_args) -> None:
    with db.session() as s:
        print(json.dumps(pipeline.refetch_screenshots(s), indent=2))


def cmd_export(_args) -> None:
    from . import export

    with db.session() as s:
        res = export.export_now(s)
    print(json.dumps(res, indent=2))


def cmd_status(_args) -> None:
    s = db.session()
    print("tasks:", s.scalar(select(func.count()).select_from(Task)))
    print("versions:", s.scalar(select(func.count()).select_from(TaskVersion)),
          "| latest:", s.scalar(select(func.count()).select_from(TaskVersion).where(TaskVersion.is_latest)))
    print("audit state:", dict(Counter(s.scalars(select(TaskVersion.audit_state)))))
    print("evidence:", dict(Counter(s.scalars(select(Evidence.status)))))
    rows = s.execute(select(Finding.severity, Finding.check_id, func.count()).group_by(Finding.severity, Finding.check_id)
                     .order_by(Finding.severity, Finding.check_id)).all()
    print("findings:")
    for sev, check, cnt in rows:
        print(f"  {sev:8} {check:4} {cnt}")
    last = s.scalar(select(Run).order_by(Run.id.desc()))
    if last:
        print(f"last run: {last.id} {last.status} {last.source_file}")


def main() -> None:
    p = argparse.ArgumentParser(prog="spark_audit")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="import an export and run checks")
    r.add_argument("file")
    r.add_argument("--no-download", action="store_true", help="skip copying screenshots")
    r.add_argument("--recheck", action="store_true", help="re-run import and rule checks on every stored version")
    r.set_defaults(func=cmd_run)
    a = sub.add_parser("agent", help="run the independent decision (calls Claude) on auditable versions")
    a.add_argument("--limit", type=int, help="decide at most N versions")
    a.add_argument("--alloc", action="append", help="only this alloc_id (repeatable)")
    a.add_argument("--redo", action="store_true", help="decide again versions that already have a decision")
    a.set_defaults(func=cmd_agent)
    rr = sub.add_parser("recheck-rules", help="re-run rule checks on stored versions with the current rules")
    rr.set_defaults(func=cmd_recheck_rules)
    b = sub.add_parser("benchmark", help="score the agent against human-audited answers")
    b.add_argument("--key", help="answer key CSV (task_id, correct_answer[, note])")
    b.add_argument("--rescore", action="store_true", help="re-apply current rules to stored readings; no model calls")
    b.set_defaults(func=cmd_benchmark)
    rf = sub.add_parser("refetch", help="retry expired or failed screenshots (uses S3 when configured)")
    rf.set_defaults(func=cmd_refetch)
    ex = sub.add_parser("export", help="export results to the Google Sheet set on the Export tab")
    ex.set_defaults(func=cmd_export)
    st = sub.add_parser("status", help="print counts")
    st.set_defaults(func=cmd_status)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
