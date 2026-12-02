# SparkVal automated audit

Implements the design in *Project SparkVal Automated Audit Pipeline: Design* (Google Doc).
Scope: SparkVal, Normal Match. SparkCV comes later.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Run from the browser

```bash
.venv/bin/streamlit run dashboard/app.py
```

On the **Run audit** tab: upload the SparkVal export, press **Run**, and download the results
(`<file>_audit_tasks.csv`, one row per task, and `<file>_audit_findings.csv`, every finding).

## Run from the command line

```bash
# 1. Import a shift export: ingestion, import checks, screenshot copy, rule checks
.venv/bin/python -m spark_audit run "doc/Audit - Spark MX - 23_11_Val_NM.csv"

# 2. Independent decision (calls Claude with the two screenshots), then stage comparison
#    Needs ANTHROPIC_API_KEY (or an `ant auth login` profile). Try a few first:
.venv/bin/python -m spark_audit agent --limit 5

# 3. Counts, and the dashboard
.venv/bin/python -m spark_audit status
.venv/bin/streamlit run dashboard/app.py
```

Running `run` again on the same file imports nothing twice. `--recheck` re-runs the import and
rule checks on every stored version (use it after changing a rule).

### After changing the prompt or the rules

```bash
.venv/bin/python -m spark_audit benchmark --rescore   # current rules on stored model readings (seconds, no model calls)
.venv/bin/python -m spark_audit recheck-rules         # re-run R1-R7 on stored versions
.venv/bin/python -m spark_audit agent --redo --alloc <alloc_id> ...   # decide again with the current prompt
.venv/bin/python -m spark_audit benchmark             # newest decisions against the human answer key
```

The answer key is `data/benchmarks/spark_val_2026-11.csv` (task_id, correct_answer, note): the 19 SparkVal
tasks a human audited, with the 2 Dec evaluation corrections. Add tasks to it as more human audits come in;
`tests/test_rules_engine.py` also pins each case from that delta (`test_delta_*`).

LLM for the independent decision: put the gateway in `.env` (copy `.env.example`):
`GAB_LLM_BASE_URL`, `GAB_LLM_API_KEY`, `GAB_LLM_MODEL`, `GAB_LLM_TIMEOUT_SECONDS`, `GAB_LLM_TEMPERATURE`.
The gateway is on the internal network, so connect to the VPN first. Without these settings the
platform falls back to the Anthropic API (`ANTHROPIC_API_KEY`). `.env` is git-ignored.

Settings (environment variables): `SPARK_DB_URL` (default SQLite in `data/`; any SQLAlchemy URL,
e.g. Postgres), `SPARK_DATA_DIR`, `SPARK_MODEL` (default `claude-opus-5-5`), `SPARK_EFFORT` (default `high`).

## How it maps to the design doc

| Doc section | Code |
|---|---|
| Ingestion, task versions | `spark_audit/ingest.py` |
| Import checks (IC2 to IC6) | `spark_audit/checks/import_checks.py` |
| Normalisation | `spark_audit/normalise.py` |
| Evidence collection | `spark_audit/evidence.py` (copies screenshots before the 7-day links expire) |
| Rule checks (R1 to R11) | `spark_audit/checks/rule_checks.py`, R6/R7 in `pipeline.py`, R8-R11 in `agent/run.py` |
| Barcode and multi-pack evidence | `spark_audit/agent/identity.py` |
| Benchmark against human audits | `spark_audit/benchmark.py` |
| Independent decision: attribute extraction | `spark_audit/agent/extract.py` |
| Match-type checks C1 to C12 | `spark_audit/agent/rules_engine.py` |
| Stage comparison | `spark_audit/compare.py` |
| Scoring and routing | `pipeline.apply_decision`, severities in each check |
| Storage | `spark_audit/db.py` |
| Review queue and dashboard | `dashboard/app.py` |
| Training Guide V3 values (keywords, standard comments, categories, competitors) | `spark_audit/rules/rules_v3.yaml` |

## Check IDs

| ID | Check | Severity |
|---|---|---|
| IC2 | Required values present (blocks the audit) | Info |
| IC3 | IDs agree with links (item_id, comp_id, alloc_id) | Info |
| IC4 | Screenshot list readable; link expiry | Info |
| IC5 | Known match types and statuses | Info |
| IC6 | sqc_snapshot is valid JSON | Info |
| R1 | Required field empty (match type, comment, Note) | Major |
| R2 | Page problem Note is "Page Error" (old "Comp error"/"Ref 404": Minor reminder) | Major / Minor |
| R3 | Exact Match Note blank or N/A | Major |
| R4 | Note uses client keywords | Major / Minor |
| R5 | Incorrect Match comment names WM/OC values (any wording accepted) | Minor |
| R6 | Screenshots present | Major |
| R7 | Rework repeats an answer a reviewer had changed | Major |
| R8 | Out of stock shown but not mentioned in the comment | Minor |
| R9 | Screenshot without a visible capture timestamp | Minor |
| R10 | Screenshot not translated into English | Minor |
| R11 | Specifications section collapsed in the screenshot | Minor |
| C1 to C12 | Match-type checks (wrong match type) | Critical; Major for a reviewer who approved it |

R and IC findings are format findings: they appear in `format_result` / `audit_format_result`, apart from the
match-type result (`result` / `audit_result`), so a wording issue never shows as a Critical task.

Rules v3.1 (2 Dec delta): a barcode match (WM `/ip/00…` vs competitor barcode, SKU or URL) is strong evidence
of the same product; a multi-pack on one side ("x3", "pack of 3") is an Incorrect Match on Pack; C7 ignores
packaging labels (Container vs Jar) when the pack is the same; C8/C9 give Not Sure only for a missing,
variant-defining attribute that cannot be inferred from images, title or barcode. Agent Not Sure decisions
always go to human review.

## Tests

```bash
.venv/bin/python -m pytest -q
```
