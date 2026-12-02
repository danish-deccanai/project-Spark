"""SparkVal audit dashboard.  Run:  .venv/bin/streamlit run dashboard/app.py"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

import anthropic
import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spark_audit import config, db, export, pipeline, report, review  # noqa: E402
from spark_audit.agent import extract, run as agent_run  # noqa: E402
from spark_audit.db import (  # noqa: E402
    AuditDecision, Evidence, Finding, Run, StageResult, StageSubmission, Task, TaskVersion, effective_severity,
)

st.set_page_config(page_title="SparkVal Audit", layout="wide")
SEV_ORDER = ["Critical", "Major", "Minor", "Info"]
STAGE_LABEL = {"ann": "Annotation", "qc": "QC", "sqc": "SQC", None: "Task"}

# Source groups shown as a header row above the column names of every table.
G_TASK, G_SHEET, G_AGENT = "Task", "Submitted (sheet)", "Agent"
G_CMP, G_FIND, G_REVIEW = "Agent vs submitted", "Findings (rule checks + agent)", "T&Q review"
FOUND_BY = {"import": "Import check", "rule": "Rule check", "agent": "Agent (screenshots)",
            "comparison": "Agent vs submitted"}


# Soft background + dark text, readable in light and dark themes.
_RED, _ORANGE, _YELLOW = ("#fde2e1", "#8a1c14"), ("#fde9d4", "#8a4b0f"), ("#fff4c2", "#6b5a00")
_GREEN, _BLUE, _GREY = ("#dcf5e3", "#1d6b35"), ("#dbe7fe", "#1e4fa3"), ("#eceff3", "#4a5565")
CELL_COLORS = {
    # severity
    "Critical": _RED, "Major": _ORANGE, "Minor": _YELLOW, "No Error": _GREEN, "Info": _GREY,
    # stage outcome against the agent's decision
    "correct": _GREEN, "error_made": _RED, "error_introduced": _RED, "error_missed": _ORANGE,
    "error_corrected": _BLUE, "pending": _GREY,
    # audit status
    "Audited": _GREEN, "Need Human Review": _ORANGE, "Not Yet Auditable": _RED, "Waiting for decision": _GREY,
    # match types
    "exact_match": _GREEN, "incorrect_match": _RED, "not_sure": _YELLOW,
    "competitor_page_problem": _GREY, "reference_page_problem": _GREY,
    # attribute relation (agent output)
    "Same": _GREEN, "Same (allowed difference)": _BLUE, "Different": _RED,
    "Missing on WM": _YELLOW, "Missing on OC": _YELLOW, "Not shown on either": _GREY,
    # review and disputes
    "accepted": _GREEN, "overridden": _BLUE, "open": _ORANGE, "upheld": _BLUE, "rejected": _GREY,
}
BADGE = {"Critical": "red", "Major": "orange", "Minor": "yellow", "No Error": "green", "Info": "gray",
         "exact_match": "green", "incorrect_match": "red", "not_sure": "orange",
         "competitor_page_problem": "gray", "reference_page_problem": "gray"}
pd.set_option("styler.render.max_elements", 2_000_000)


def _paint(v) -> str:
    c = CELL_COLORS.get(v) if isinstance(v, str) else None
    return f"background-color: {c[0]}; color: {c[1]}; font-weight: 600" if c else ""


def badge(text: str, color: str) -> str:
    return f":{color}-badge[{text}]"


def grouped(df: pd.DataFrame, groups: dict[str, list[str]]):
    """Order columns by group, add the group name as a header row above them, and colour status cells."""
    cols = [c for cols in groups.values() for c in cols if c in df.columns]
    out = df[cols].copy()
    owner = {c: g for g, cs in groups.items() for c in cs}
    out.columns = pd.MultiIndex.from_tuples([(owner[c], c) for c in cols])
    return out.style.map(_paint)


COLUMNS = {
    "tasks": ["task_id", "item_id", "retailer", "in_scope", "wrt_link", "comp_link"],
    "versions": ["alloc_id", "task_id", "version", "updated_at", "is_latest", "audit_state", "not_auditable_reason"],
    "stages": ["alloc_id", "stage", "user", "status", "match_type", "comment", "note", "changed",
               "reviewer_comments", "time_mins"],
    "findings": ["id", "alloc_id", "task_id", "stage", "source", "check_id", "severity", "error_type", "message",
                 "root_cause", "confidence", "needs_review", "reviewed", "review", "effective_severity",
                 "queue_reason", "dispute", "dispute_by", "dispute_reason"],
    "decisions": ["alloc_id", "audit_match_type", "check_id", "explanation", "confidence", "needs_review", "model",
                  "deciding", "comparison", "prompt_version", "rules_version", "decided_at"],
    "results": ["alloc_id", "stage", "outcome"],
}


@st.cache_data(ttl=30)
def load() -> dict[str, pd.DataFrame]:
    """Every table keeps its columns even when empty, so filters work before any data exists."""
    with db.session() as s:
        rows = {
            "tasks": [(t.task_id, t.item_id, t.retailer, t.retailer_in_scope, t.wrt_link, t.comp_link)
                      for t in s.scalars(select(Task))],
            "versions": [(v.alloc_id, v.task_id, v.alloc_version, v.updated_at, v.is_latest, v.audit_state,
                          v.not_auditable_reason) for v in s.scalars(select(TaskVersion))],
            "stages": [(x.alloc_id, x.stage, x.user_name, x.status, x.match_type, x.comment, x.note, x.changed,
                        x.reviewer_comments, x.time_mins) for x in s.scalars(select(StageSubmission))],
            "findings": [(f.id, f.alloc_id, f.task_id, f.stage, f.source, f.check_id, f.severity, f.error_type, f.message,
                          f.root_cause, f.confidence, f.needs_review, bool(f.reviews),
                          f.reviews[-1].decision if f.reviews else None, effective_severity(f), review.queue_reason(f),
                          f.disputes[-1].status if f.disputes else None,
                          f"{f.disputes[-1].raised_by} ({f.disputes[-1].role})" if f.disputes else None,
                          f.disputes[-1].reason if f.disputes else None) for f in s.scalars(select(Finding))],
            "decisions": [(d.alloc_id, d.match_type, d.check_id, d.explanation, d.confidence, d.needs_review, d.model,
                           d.deciding_attributes or [], d.comparison or {}, d.prompt_version, d.rules_version, d.created_at)
                          for d in s.scalars(select(AuditDecision).order_by(AuditDecision.created_at))],
            "results": [(r.alloc_id, r.stage, r.outcome) for r in s.scalars(select(StageResult))],
        }
    out = {name: pd.DataFrame(rows[name], columns=cols) for name, cols in COLUMNS.items()}
    # A task can be decided again after a prompt or rules change: show the newest decision only.
    out["decisions"] = out["decisions"].drop_duplicates("alloc_id", keep="last").reset_index(drop=True)
    return out


data = load()
tasks, versions, stages, findings = data["tasks"], data["versions"], data["stages"], data["findings"]
# Severity after T&Q review: shown next to the original; "No Error" when the reviewer removed it.
findings["severity_after_review"] = [
    ("" if not reviewed else (eff if isinstance(eff, str) else "No Error"))
    for reviewed, eff in zip(findings.reviewed, findings.effective_severity)]
findings["current_severity"] = findings.effective_severity.fillna("No Error")
decisions, results = data["decisions"], data["results"]

st.title("SparkVal Audit")

tab_home, tab_overview, tab_people, tab_findings, tab_review, tab_task, tab_download, tab_export = st.tabs(
    ["Run audit", "Overview", "Annotators and QC", "Findings", "Review queue", "Task view", "Download Data", "Export"])

# ---------------- Run audit: upload, run, output ----------------
with tab_home:
    st.caption("Upload the Audit - Spark MX SparkVal export, press Run, and get the audit for every task in it.")

    upload = st.file_uploader("SparkVal export (.csv)", type=["csv"], key="upload_csv")
    # The model is configured in .env (GAB_LLM_*), or ANTHROPIC_API_KEY as a fallback; nothing to set here.
    gateway = extract.GatewayClient.from_env()
    model_configured = gateway is not None or bool(os.environ.get("ANTHROPIC_API_KEY"))

    if st.button("Run", type="primary", disabled=upload is None, key="btn_run", width="stretch"):
        uploads = config.DATA_DIR / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        dest = uploads / f"{datetime.now():%Y%m%d-%H%M%S}_{Path(upload.name).name}"
        dest.write_bytes(upload.getvalue())
        s_run = db.session()
        try:
            with st.status("Running the audit...", expanded=True) as status:
                st.write("Importing, copying screenshots and running checks...")
                run = pipeline.run_file(s_run, dest, download=True)
                if run.status == "failed":
                    status.update(label="Run stopped", state="error")
                    st.error(f"Import stopped: {run.summary.get('error')}")
                    st.stop()
                ids = report.task_ids_in_file(dest)
                blank = run.summary.get("blank_rows", 0)
                st.write(f"File: {run.rows_read} rows, {run.rows_read - blank} with data"
                         + (f" ({blank} empty rows skipped)" if blank else "")
                         + f", {len(ids)} tasks. New versions imported: {run.versions_new}; "
                           f"already imported earlier: {run.versions_existing}.")

                ai_note = None
                if model_configured:
                    file_allocs = set(s_run.scalars(select(TaskVersion.alloc_id).where(TaskVersion.task_id.in_(ids))))
                    todo = [v.alloc_id for v in agent_run.pending_versions(s_run) if v.alloc_id in file_allocs]
                    if todo:
                        bar = st.progress(0.0, text=f"Independent decision: 0 of {len(todo)}")

                        def progress(done: int, total: int, alloc_id: str) -> None:
                            bar.progress(done / total, text=f"Independent decision: {done} of {total}")

                        client = gateway or anthropic.Anthropic()
                        counts = agent_run.run_agent(s_run, alloc_ids=todo, client=client, on_progress=progress)
                        ai_note = f"Independent decision: {counts['decided']} decided, {counts['skipped']} could not be decided."
                    else:
                        ai_note = "Independent decision: nothing new to decide in this file."
                else:
                    ai_note = "Independent decision skipped: no model configured in .env."
                st.write(ai_note)
                exp_settings = export.load_settings()
                if exp_settings.auto_after_run and exp_settings.sheet_url:
                    st.write("Exporting results to the sheet...")
                    res = export.export_now(s_run, exp_settings)
                    ai_note += (f" Export: {res['rows_updated']} rows updated, {res['rows_added']} added"
                                f"{' (dry run, local file)' if res.get('mode') == 'dry_run' else ''}."
                                if res.get("ok") else f" Export failed: {res.get('error')}")
                    st.write(ai_note.split(" Export")[-1].strip() if res.get("ok") else f"Export failed: {res.get('error')}")
                status.update(label="Run complete", state="complete", expanded=False)
        finally:
            s_run.close()
        st.session_state["last_run"] = {"file": upload.name, "path": str(dest), "task_ids": ids, "note": ai_note}
        load.clear()

    last = st.session_state.get("last_run")
    if last:
        with db.session() as s_out:
            task_df, finding_df = report.build(s_out, last["task_ids"])
        st.subheader(f"Output: {last['file']}", divider="blue")
        st.caption(f"Only the {len(task_df)} tasks in this file. The other tabs cover every task imported so far. "
                   + last["note"])
        status_counts = task_df.audit_status.value_counts()
        result_counts = task_df.result.value_counts()
        m = st.columns(6)
        m[0].metric("Tasks", len(task_df), border=True)
        m[1].metric("Audited", int(status_counts.get("Audited", 0)), border=True)
        m[2].metric("Need human review", int(status_counts.get("Need Human Review", 0)), border=True)
        m[3].metric("Critical", int(result_counts.get("Critical", 0)), border=True)
        m[4].metric("Major", int(result_counts.get("Major", 0)), border=True)
        m[5].metric("No error", int(result_counts.get("No Error", 0)), border=True)

        show = st.radio("Show", ["All tasks", "Tasks with errors", "Need human review"], horizontal=True, key="out_filter")
        view = task_df
        if show == "Tasks with errors":
            view = task_df[task_df.result.isin(["Critical", "Major"])]
        elif show == "Need human review":
            view = task_df[task_df.needs_review]
        st.dataframe(grouped(view, {
            G_TASK: ["task_id", "retailer"],
            G_AGENT: ["audit_status", "audit_match_type"],
            G_SHEET: ["ann_answer", "qc_answer", "sqc_answer"],
            G_CMP: ["ann_outcome", "qc_outcome", "sqc_outcome", "critical"],
            G_FIND: ["result", "format_result", "major", "minor", "findings"],
        }), width="stretch", hide_index=True)
        st.caption("result counts only match-type errors (Critical / Major). format_result is the worst Note, "
                   "comment or screenshot finding, reported separately so a wording issue never shows as Critical.")
        stem = Path(last["file"]).stem
        d1, d2 = st.columns(2)
        d1.download_button("Download task results (CSV)", task_df.to_csv(index=False).encode("utf-8"),
                           file_name=f"{stem}_audit_tasks.csv", mime="text/csv", key="dl_tasks", width="stretch")
        d2.download_button("Download all findings (CSV)", finding_df.to_csv(index=False).encode("utf-8"),
                           file_name=f"{stem}_audit_findings.csv", mime="text/csv", key="dl_findings", width="stretch")
        st.caption("Open any task in the Task view tab for its screenshots and stage-by-stage detail.")

if versions.empty:
    for t in (tab_overview, tab_people, tab_findings, tab_review, tab_task, tab_download):
        with t:
            st.info("No data yet. Upload an export on the Run audit tab.")
    st.stop()

latest = versions[versions.is_latest]

# ---------------- Overview ----------------
with tab_overview:
    st.caption("All tasks imported so far, from every uploaded file. The Run audit tab shows only the last file.")
    audited = (latest.audit_state == "audited").sum()
    not_auditable = (latest.audit_state == "not_yet_auditable").sum()
    pending = len(latest) - audited - not_auditable
    c = st.columns(5)
    c[0].metric("Tasks imported", len(tasks), border=True)
    c[1].metric("Versions (incl. rework)", len(versions), border=True)
    c[2].metric("Audited", int(audited), border=True)
    c[3].metric("Waiting for decision", int(pending), border=True)
    c[4].metric("Not yet auditable", int(not_auditable), border=True)
    st.caption(f"Coverage check: {int(audited)} audited + {int(pending)} waiting + {int(not_auditable)} not auditable "
               f"= {int(audited + pending + not_auditable)} latest versions = {len(tasks)} tasks.")

    if not findings.empty:
        left, right = st.columns(2)
        with left:
            st.subheader("Findings by severity and stage", divider="blue")
            fx = findings.dropna(subset=["effective_severity"]).assign(severity=lambda d: d.effective_severity)
            pivot = (fx.assign(stage=fx.stage.map(STAGE_LABEL))
                     .pivot_table(index="severity", columns="stage", values="id", aggfunc="count", fill_value=0)
                     .reindex([s for s in SEV_ORDER if s in set(fx.severity)]))
            pv = pivot.reset_index()
            st.dataframe(grouped(pv, {G_FIND: list(pv.columns)}), width="stretch", hide_index=True)
        with right:
            st.subheader("Findings by type", divider="blue")
            by_type = (fx.groupby(["severity", "error_type"]).size().rename("count").reset_index()
                       .sort_values("count", ascending=False))
            st.dataframe(grouped(by_type, {G_FIND: list(by_type.columns)}), width="stretch", hide_index=True)

    if not results.empty:
        st.subheader("Stage outcomes against the audit decision", divider="blue")
        oc = results.assign(stage=results.stage.map(STAGE_LABEL)).pivot_table(
            index="outcome", columns="stage", values="alloc_id", aggfunc="count", fill_value=0)
        ocv = oc.reset_index()
        st.dataframe(grouped(ocv, {G_CMP: list(ocv.columns)}), width="stretch", hide_index=True)
    else:
        st.info("No independent decisions yet. Run them from the Run audit tab.")

    st.subheader("Retailers", divider="blue")
    ret = tasks.groupby(["retailer", "in_scope"]).size().rename("tasks").reset_index().sort_values("tasks", ascending=False)
    st.dataframe(grouped(ret, {G_SHEET: ["retailer", "tasks"], G_TASK: ["in_scope"]}), width="stretch", hide_index=True)

# ---------------- People ----------------
with tab_people:
    st.caption("Errors are counted on each person's own stage. Weighted score uses the Audit Specification weights "
               "(Critical 1.0, Major 0.5, Minor 0). Findings T&Q overrode (including upheld disputes) do not count.")
    if findings.empty:
        st.info("No findings yet.")
    else:
        f = (findings.dropna(subset=["stage", "effective_severity"]).assign(severity=lambda d: d.effective_severity)
             .merge(stages[["alloc_id", "stage", "user"]], on=["alloc_id", "stage"]))
        f["weight"] = f.severity.map({"Critical": 1.0, "Major": 0.5}).fillna(0.0)
        tasks_per_user = stages.groupby(["stage", "user"]).alloc_id.nunique().rename("tasks")
        agg = f.groupby(["stage", "user"]).agg(
            critical=("severity", lambda x: (x == "Critical").sum()),
            major=("severity", lambda x: (x == "Major").sum()),
            minor=("severity", lambda x: (x == "Minor").sum()),
            weighted=("weight", "sum"),
        )
        table = tasks_per_user.to_frame().join(agg).fillna(0).reset_index()
        table["errors_per_task"] = (table.weighted / table.tasks).round(2)
        table["stage"] = table.stage.map(STAGE_LABEL)
        stage_pick = st.radio("Stage", ["Annotation", "QC", "SQC"], horizontal=True)
        st.dataframe(grouped(table[table.stage == stage_pick].sort_values("weighted", ascending=False), {
            G_SHEET: ["stage", "user", "tasks"],
            G_CMP: ["critical"],
            G_FIND: ["major", "minor", "weighted", "errors_per_task"],
        }), width="stretch", hide_index=True)

# ---------------- Findings ----------------
with tab_findings:
    if findings.empty:
        st.info("No findings yet.")
    else:
        c1, c2, c3, c4 = st.columns(4)
        sev = c1.multiselect("Severity (after review)", [*SEV_ORDER, "No Error"], default=["Critical", "Major"],
                             help="Uses the reviewer's severity when a finding has been reviewed.")
        stg = c2.multiselect("Stage", ["ann", "qc", "sqc"], default=["ann", "qc", "sqc"], format_func=STAGE_LABEL.get)
        chk = c3.multiselect("Check", sorted(findings.check_id.unique()))
        only_latest = c4.checkbox("Latest versions only", value=True)
        view = findings[findings.current_severity.isin(sev) & (findings.stage.isin(stg) | findings.stage.isna())]
        if chk:
            view = view[view.check_id.isin(chk)]
        if only_latest:
            view = view[view.alloc_id.isin(latest.alloc_id)]
        st.write(f"{len(view)} findings")
        st.dataframe(grouped(view.assign(stage=view.stage.map(STAGE_LABEL), found_by=view.source.map(FOUND_BY)), {
            G_TASK: ["task_id", "stage"],
            G_FIND: ["found_by", "severity", "check_id", "error_type", "message", "root_cause"],
            G_REVIEW: ["review", "severity_after_review", "dispute"],
        }), width="stretch", hide_index=True)
        st.caption("severity is what the audit found and is never changed; severity_after_review is the reviewer's "
                   "decision, and is the one used in scores and totals.")

# ---------------- Review queue ----------------
with tab_review:
    st.caption("Findings that need a human decision: Critical findings, low-confidence or unsettled decisions, "
               "failed agent reads, failed screenshot captures, and disputed findings. Your decision is stored next "
               "to the automated finding; the finding itself is never changed.")
    queue = findings[findings.queue_reason.notna()]
    if queue.empty:
        st.success("Nothing waiting for review.")
    else:
        counts = queue.queue_reason.value_counts()
        st.write(f"{len(queue)} findings waiting: " + ", ".join(f"{n} {k.lower()}" for k, n in counts.items()))
        qi = queue.set_index("id")
        pick = st.selectbox("Finding", queue.id.tolist(),
                            format_func=lambda i: f"#{i} · {qi.loc[i, 'queue_reason']} · {qi.loc[i, 'severity']} · "
                                                  f"{qi.loc[i, 'task_id']} · {qi.loc[i, 'message'][:70]}")
        row = qi.loc[pick]
        reason_color = {"Disputed": "violet", "Critical finding": "red", "Screenshot capture failed": "orange",
                        "Agent could not decide": "orange"}.get(row.queue_reason, "blue")
        st.markdown(f"**Why it is here:** {badge(row.queue_reason, reason_color)}")
        st.markdown(f"{badge(row.severity, BADGE.get(row.severity, 'gray'))} **{row.error_type}** "
                    f"({STAGE_LABEL.get(row.stage)}) · task {row.task_id}")
        st.write(row.message)
        disputed = row.queue_reason == "Disputed"
        if disputed:
            st.warning(f"Disputed by {row.dispute_by}: {row.dispute_reason}")
        st.caption("Open the task in Task view to see the screenshots and the agent's reading.")
        options = (["Finding stands (reject the dispute)", "Finding is wrong (uphold the dispute)"] if disputed
                   else ["Finding is correct (accept)", "Finding is wrong (override)"])
        with st.form(f"review_{pick}"):
            reviewer = st.text_input("Reviewer", key=f"reviewer_{pick}")
            choice = st.radio("Decision", options, key=f"decision_{pick}")
            final = st.selectbox("Final severity", ["(same)", *SEV_ORDER, "No Error"], key=f"final_{pick}",
                                 help="Optional. 'No Error' or overriding without a new severity removes the finding "
                                      "from the scores.")
            comment = st.text_area("Comment", key=f"comment_{pick}")
            if st.form_submit_button("Save review"):
                try:
                    with db.session() as s_rev:
                        review.save_review(s_rev, int(pick), reviewer,
                                       "accepted" if choice == options[0] else "overridden",
                                           None if final == "(same)" else final, comment)
                except ValueError as exc:
                    st.error(str(exc))
                else:
                    load.clear()
                    st.success("Review saved.")
                    st.rerun()


REL_LABEL = {"same": "Same", "equivalent": "Same (allowed difference)", "different": "Different",
             "missing_ref": "Missing on WM", "missing_oc": "Missing on OC", "missing_both": "Not shown on either"}


def agent_output(d) -> None:
    """The independent decision and everything the model read from the two screenshots."""
    st.subheader("Agent audit output", divider="blue")
    mt = d.audit_match_type or "not validated"
    conf_color = "green" if d.confidence >= 0.8 else "orange" if d.confidence >= 0.6 else "red"
    st.markdown(f"**Decision:** {badge(mt, BADGE.get(mt, 'gray'))} · **decided by** {badge(d.check_id, 'blue')} · "
                f"**confidence** {badge(f'{d.confidence:.0%}', conf_color)}"
                + (f" · {badge('needs human review', 'orange')}" if d.needs_review else ""))
    st.caption(f"Reason: {d.explanation}")
    c0 = d.comparison or {}
    if c0.get("evidence"):
        st.markdown("**Evidence:** " + " · ".join(c0["evidence"]))
    if c0.get("confidence_reasons"):
        st.caption("Confidence: " + "; ".join(c0["confidence_reasons"]))
    st.caption(f"Model: {d.model} · prompt {d.prompt_version} · rules {d.rules_version} · {d.decided_at:%Y-%m-%d %H:%M}")
    c = d.comparison or {}
    if not c:
        return
    deciding = set(d.deciding or [])
    if d.check_id in ("C1", "C2"):
        why = ("a page problem (404, search results or redirect)" if d.check_id == "C1"
               else "the product is exclusive to the client")
        st.info(f"The attributes below were read but not compared: the decision was made at {d.check_id} "
                f"because of {why}.")

    def row(name, entry, key):
        entry = entry or {}
        return {"attribute": name, "WM (reference)": entry.get("ref") or "", "OC (competitor)": entry.get("oc") or "",
                "relation": REL_LABEL.get(entry.get("relation"), entry.get("relation") or ""),
                "kind": entry.get("kind") or "", "inferred": entry.get("inferred") or "",
                "note": entry.get("exception") or "", "where it was read": entry.get("source") or "",
                "decided the result": "Yes" if key in deciding else ""}

    rows = [row("Brand", {**(c.get("brand") or {}),
                          "exception": f"OC shows: {(c.get('brand') or {}).get('oc_role', 'unknown')}"}, "brand"),
            row("Product type", {**(c.get("product_type") or {}),
                                 "exception": "extra items included" if (c.get("product_type") or {}).get("extra_items") else ""},
                "product_type"),
            row("Model number", c.get("model_number"), "model_number"),
            {"attribute": "Condition", "WM (reference)": (c.get("condition") or {}).get("ref") or "(not stated = new)",
             "OC (competitor)": (c.get("condition") or {}).get("oc") or "(not stated = new)", "relation": "",
             "note": "", "where it was read": "", "decided the result": "Yes" if "condition" in deciding else ""}]
    for name, entry in (c.get("attributes") or {}).items():
        rows.append(row(name.replace("_", " ").capitalize(), entry, name))
    for name, key in (("Title", "title"), ("Barcode / SKU", "barcode"), ("Units in listing", "units")):
        if c.get(key):
            rows.append(row(name, {**c[key], "relation": ""}, "pack" if key == "units" else key))
    rows = [{k: r.get(k, "") for k in ["attribute", "WM (reference)", "OC (competitor)", "relation", "kind",
                                       "inferred", "note", "where it was read", "decided the result"]} for r in rows]
    st.dataframe(grouped(pd.DataFrame(rows), {G_AGENT: ["attribute", "WM (reference)", "OC (competitor)", "relation",
                                                        "kind", "inferred", "note", "where it was read",
                                                        "decided the result"]}),
                 width="stretch", hide_index=True)

    oos, ts = c.get("out_of_stock") or {}, c.get("timestamp_visible") or {}
    yn = lambda b: "Yes" if b else "No"  # noqa: E731
    page = pd.DataFrame([
        {"check": "Page shown", "WM": c.get("reference_page"), "OC": c.get("competitor_page")},
        {"check": "Out of stock", "WM": yn(oos.get("ref")), "OC": yn(oos.get("oc"))},
        {"check": "Capture timestamp visible", "WM": yn(ts.get("ref")), "OC": yn(ts.get("oc"))},
        {"check": "Screenshot language", "WM": (c.get("screenshot_language") or {}).get("ref") or "-",
         "OC": (c.get("screenshot_language") or {}).get("oc") or "-"},
        {"check": "Specs section collapsed", "WM": yn((c.get("specs_collapsed") or {}).get("ref")),
         "OC": yn((c.get("specs_collapsed") or {}).get("oc"))},
        {"check": "Page contradicts itself", "WM": yn(c.get("page_conflict")), "OC": ""},
    ])
    left, right = st.columns([2, 3])
    left.dataframe(grouped(page, {G_AGENT: ["check", "WM", "OC"]}), width="stretch", hide_index=True)
    right.write(f"**Images match:** {yn(c.get('images_match'))} · **Linked variant:** {c.get('linked_variant')} · "
                f"**Client-exclusive:** {yn(c.get('client_exclusive'))} · **Category:** {c.get('category') or 'other'} · "
                f"**Model's confidence:** {c.get('confidence')}")
    if c.get("notes"):
        right.caption(f"Model's note for reviewers: {c['notes']}")


# ---------------- Task view ----------------
with tab_task:
    task_id = st.selectbox("Task", sorted(tasks.task_id))
    t = tasks.set_index("task_id").loc[task_id]
    st.write(f"**Item** {t.item_id} · **Retailer** {t.retailer}{'' if t.in_scope else ' (not in competitor list)'}")
    st.write(f"[Walmart page]({t.wrt_link}) · [Competitor page]({t.comp_link})")
    tv = versions[versions.task_id == task_id].sort_values("updated_at")
    for _, v in tv.iterrows():
        label = f"Version {v.version} · {v.alloc_id} · {v.updated_at}" + ("  (latest)" if v.is_latest else "")
        with st.expander(label, expanded=bool(v.is_latest)):
            if v.audit_state == "not_yet_auditable":
                st.warning(f"Not yet auditable: {v.not_auditable_reason}")
            d = decisions[decisions.alloc_id == v.alloc_id]
            if d.empty:
                st.info("Agent audit output: no independent decision yet for this version.")
            else:
                agent_output(d.iloc[-1])
            st.markdown("**Submitted answers and outcome against the agent's decision**")
            sv = stages[stages.alloc_id == v.alloc_id].set_index("stage").reindex(["ann", "qc", "sqc"])
            r = results[results.alloc_id == v.alloc_id].set_index("stage") if not results.empty else pd.DataFrame()
            sv["outcome"] = r.outcome if not r.empty else None
            st.dataframe(grouped(sv.reset_index().assign(stage=lambda x: x.stage.map(STAGE_LABEL)), {
                G_SHEET: ["stage", "user", "status", "match_type", "note", "comment", "changed", "reviewer_comments"],
                G_CMP: ["outcome"],
            }), width="stretch", hide_index=True)
            fv = findings[findings.alloc_id == v.alloc_id] if not findings.empty else findings
            if not fv.empty:
                st.dataframe(grouped(fv.assign(stage=fv.stage.map(STAGE_LABEL), found_by=fv.source.map(FOUND_BY)), {
                    G_TASK: ["id", "stage"],
                    G_FIND: ["found_by", "severity", "check_id", "message"],
                    G_REVIEW: ["review", "severity_after_review", "dispute"],
                }), width="stretch", hide_index=True)
                open_ids = set(fv[fv.dispute == "open"].id)
                can_dispute = fv[~fv.id.isin(open_ids)]
                if not can_dispute.empty:
                    with st.popover("Dispute a finding"):
                        with st.form(f"dispute_{v.alloc_id}"):
                            fid = st.selectbox("Finding", can_dispute.id.tolist(), key=f"dsp_f_{v.alloc_id}",
                                               format_func=lambda i: f"#{i} · {fv.set_index('id').loc[i, 'severity']} · "
                                                                     f"{fv.set_index('id').loc[i, 'message'][:70]}")
                            who = st.text_input("Your name", key=f"dsp_who_{v.alloc_id}")
                            role = st.selectbox("Role", review.ROLES, key=f"dsp_role_{v.alloc_id}")
                            why = st.text_area("Why the finding is wrong (point to the evidence, e.g. the screenshot)",
                                               key=f"dsp_why_{v.alloc_id}")
                            if st.form_submit_button("Raise dispute"):
                                try:
                                    with db.session() as s_dsp:
                                        review.raise_dispute(s_dsp, int(fid), who, role, why)
                                except ValueError as exc:
                                    st.error(str(exc))
                                else:
                                    load.clear()
                                    st.success("Dispute raised. The finding is now in the Review queue.")
                                    st.rerun()
            with db.session() as s:
                ev = {e.kind: e for e in s.scalars(select(Evidence).where(Evidence.alloc_id == v.alloc_id))}
            cols = st.columns(2)
            for col, kind, title in ((cols[0], "reference_screenshot", "Reference (WM)"),
                                     (cols[1], "competitor_screenshot", "Competitor (OC)")):
                e = ev.get(kind)
                if e and e.status == "stored" and e.local_path and Path(e.local_path).exists():
                    col.image(e.local_path, caption=title, width="stretch")
                else:
                    col.info(f"{title}: {e.status if e else 'no screenshot'}")


# ---------------- Download Data ----------------
with tab_download:
    st.caption("Every column from the input sheet, followed by the audit result columns (prefixed audit_). "
               "One row per input row. Severities are after T&Q review.")
    uploads_dir = config.DATA_DIR / "uploads"
    files = sorted(uploads_dir.glob("*.csv"), reverse=True) if uploads_dir.exists() else []
    c1, c2 = st.columns(2)
    scope = c1.selectbox("Tasks", ["All imported tasks", *[f.name for f in files]], key="dl_scope",
                         help="Pick an uploaded file to export only its tasks.")
    rows_opt = c2.radio("Rows", ["Latest version of each task", "All versions (including rework)"],
                        horizontal=True, key="dl_rows")
    ids = None if scope == "All imported tasks" else report.task_ids_in_file(uploads_dir / scope)
    with db.session() as s_dl:
        export_df, input_cols = report.full_export(s_dl, latest_only=rows_opt.startswith("Latest"), task_ids=ids)
    st.write(f"{len(export_df)} rows · {len(input_cols)} input columns + {len(report.AUDIT_COLUMNS)} audit columns")
    st.dataframe(grouped(export_df, {"Input sheet": input_cols, "Audit result": report.AUDIT_COLUMNS}),
                 width="stretch", hide_index=True)
    name = "all_tasks" if ids is None else Path(scope).stem
    st.download_button("Download CSV", export_df.to_csv(index=False).encode("utf-8-sig"),
                       file_name=f"spark_audit_{name}_{datetime.now():%Y%m%d-%H%M}.csv", mime="text/csv",
                       type="primary", key="dl_full_csv")


# ---------------- Export to Google Sheets ----------------
def export_tab() -> None:
    cfg = export.load_settings()
    key_file, sa_email = export.service_account_file(), export.service_account_email()
    st.caption("Writes the Download Data table (input columns + audit_ columns) to a separate results spreadsheet, "
               "not the Audit - Spark MX source sheet. Rows are matched by alloc_id: updated if already there, added "
               "if new. Columns added by hand and rows from earlier exports are kept.")
    if key_file and sa_email:
        st.success(f"Connected as service account **{sa_email}**. Share the sheet with this email as Editor.")
    else:
        st.warning("No Google service account configured, so exports are written to a local file (dry run). "
                   "To write to the sheet: put the service account key file on this computer, add "
                   "GOOGLE_SERVICE_ACCOUNT_FILE=<path to the key .json> to .env, restart the dashboard, and share "
                   "the sheet with the service account's email as Editor.")
    with st.form("export_settings"):
        url = st.text_input("Results spreadsheet link (a separate sheet, not the source sheet)", value=cfg.sheet_url,
                            key="exp_url", placeholder="https://docs.google.com/spreadsheets/d/...")
        tab = st.text_input("Tab name", value=cfg.tab, key="exp_tab",
                            help="Created if it does not exist. Other tabs are never touched.")
        links = st.checkbox("Include screenshot links", value=cfg.include_screenshot_links, key="exp_links",
                            help="The links give access to client screenshots until they expire.")
        auto = st.checkbox("Export automatically after each run", value=cfg.auto_after_run, key="exp_auto")
        if st.form_submit_button("Save settings"):
            if url and not export.spreadsheet_id(url):
                st.error("That does not look like a Google Sheets link.")
            elif not tab.strip():
                st.error("Enter a tab name.")
            else:
                cfg.sheet_url, cfg.tab, cfg.include_screenshot_links, cfg.auto_after_run = url.strip(), tab.strip(), links, auto
                export.save_settings(cfg)
                st.success("Settings saved.")
    if st.button("Export now", type="primary", disabled=not cfg.sheet_url, key="exp_now"):
        with st.spinner("Exporting..."), db.session() as s_exp:
            res = export.export_now(s_exp, export.load_settings())
        if res.get("ok"):
            st.success(f"Exported: {res['rows_updated']} rows updated, {res['rows_added']} added, "
                       f"{res['rows_kept']} other rows kept, {res['columns']} columns.")
        else:
            st.error(f"Export failed: {res.get('error')}")
    last = export.load_settings().last_export
    if last:
        st.markdown("**Last export**")
        if last.get("ok"):
            where = last.get("destination", "")
            shown = f"[Open the sheet]({where})" if where.startswith("http") else f"local file `{where}`"
            st.write(f"{last['at']} · tab **{last['tab']}** · {last['rows_updated']} updated, {last['rows_added']} added"
                     f" · {'Google Sheet' if last.get('mode') == 'google_sheet' else 'dry run'} · {shown}")
            if last.get("note"):
                st.caption(last["note"])
        else:
            st.write(f"{last['at']} · failed: {last.get('error')}")


with tab_export:
    export_tab()
