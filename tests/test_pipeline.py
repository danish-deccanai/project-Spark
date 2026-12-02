"""End-to-end on a small synthetic export (no network, Claude replaced by a stub)."""
import csv
import json
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import func, select

from spark_audit import db, pipeline
from spark_audit.checks.import_checks import REQUIRED_COLUMNS
from spark_audit.db import AuditDecision, Evidence, Finding, StageResult, Task, TaskVersion

URL = ("https://example-bucket.s3.amazonaws.com/x.png?X-Amz-Date=20991101T000000Z&X-Amz-Expires=604800")


def row(task, alloc_v, ann="exact_match", qc="exact_match", sqc="exact_match", updated="2026-11-23 04:00:00",
        comp_id="466684"):
    base = f"alloc_{task}"
    r = {c: "" for c in REQUIRED_COLUMNS}
    r.update({
        "task_id": task, "alloc_id": f"{base}_v{alloc_v}", "base_alloc_id": base, "alloc_version": str(alloc_v),
        "data_point_id": f"adp_{task}", "updated_at": updated, "created_at": updated,
        "item_id": "750194341666", "wrt_link": "https://www.walmart.com.mx/ip/00750194341666",
        "comp_link": "https://www.heb.com.mx/huggies-panales-ultraconfort-466684/p", "comp_id": comp_id,
        "ann_user_id": "u1", "ann_name": "Ann One", "ann_status": "SUBMITTED",
        "qc_user_id": "u2", "qc_name": "QC Two", "qc_status": "APPROVED", "qc_changed": "No",
        "sqc_user_id": "u3", "sqc_name": "SQC Three", "sqc_status": "APPROVED", "sqc_changed": "No",
        "sqc_reference_screenshots": json.dumps([{"url": URL}]),
        "sqc_competitor_screenshots": json.dumps([{"url": URL}]),
        "sqc_snapshot": json.dumps({"answers": {}}),
    })
    for stage, mt in (("ann", ann), ("qc", qc), ("sqc", sqc)):
        r[f"{stage}_match_type"] = mt
        r[f"{stage}_comment"] = ("Product and its attributes are matching" if mt == "exact_match"
                                 else "Product attributes are different. WM: Count is 60, OC: Count is 40")
        r[f"{stage}_note"] = "" if mt == "exact_match" else "Count"
    return r


@pytest.fixture
def export(tmp_path, monkeypatch):
    db.reset_for_tests(f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setattr("spark_audit.config.EVIDENCE_DIR", tmp_path / "evidence")
    rows = [
        row("T1", 1),
        row("T2", 1, ann="incorrect_match", qc="exact_match", sqc="exact_match"),
        row("T3", 1, ann="incorrect_match", qc="incorrect_match", sqc="exact_match", updated="2026-11-23 04:00:00"),
        row("T3", 2, ann="incorrect_match", qc="incorrect_match", sqc="incorrect_match", updated="2026-11-23 09:00:00"),
        row("T4", 1, comp_id="BOLSO-PARA"),
    ]
    path = tmp_path / "export.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


def test_import_is_idempotent_and_reconciles(export):
    s = db.session()
    pipeline.run_file(s, export, download=False)
    pipeline.run_file(s, export, download=False)  # same file again
    assert s.scalar(select(func.count()).select_from(Task)) == 4
    assert s.scalar(select(func.count()).select_from(TaskVersion)) == 5
    assert s.scalar(select(func.count()).select_from(TaskVersion).where(TaskVersion.is_latest)) == 4
    latest_t3 = s.scalar(select(TaskVersion).where(TaskVersion.task_id == "T3", TaskVersion.is_latest))
    assert latest_t3.alloc_version == 2
    ic3 = s.scalars(select(Finding).where(Finding.check_id == "IC3")).all()
    assert len(ic3) == 1 and "BOLSO-PARA" in ic3[0].message
    # R7: T3 v2 annotation repeats the answer SQC changed in v1
    assert s.scalar(select(func.count()).select_from(Finding).where(Finding.check_id == "R7")) == 1


class FakeClient:
    """Stands in for anthropic.Anthropic: returns a fixed comparison."""

    def __init__(self, payload):
        text = json.dumps(payload)
        msg = SimpleNamespace(stop_reason="end_turn", stop_details=None, model="claude-opus-5-5",
                              content=[SimpleNamespace(type="text", text=text)],
                              usage=SimpleNamespace(input_tokens=10, output_tokens=10))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: msg))


def exact_payload():
    pair = lambda: {"ref": "x", "oc": "x", "relation": "same"}  # noqa: E731
    return {
        "reference_page": "ok", "competitor_page": "ok", "client_exclusive": False,
        "condition": {"ref": "", "oc": ""},
        "brand": {**pair(), "oc_role": "brand"}, "product_type": {**pair(), "extra_items": False},
        "model_number": pair(), "attributes": [{"name": "count", "ref": "60", "oc": "60", "relation": "same", "exception": ""}],
        "category": "other", "images_match": True, "linked_variant": "not_applicable",
        "out_of_stock": {"ref": False, "oc": True}, "timestamp_visible": {"ref": True, "oc": True},
        "confidence": "high", "notes": "",
    }


def test_agent_stage_comparison(export, tmp_path):
    from spark_audit.agent.run import run_agent

    s = db.session()
    pipeline.run_file(s, export, download=False)
    # Pretend the screenshots were copied.
    img = tmp_path / "shot.png"
    Image.new("RGB", (100, 300), "white").save(img)
    for ev in s.scalars(select(Evidence)):
        ev.status, ev.local_path = "stored", str(img)
    s.commit()

    counts = run_agent(s, client=FakeClient(exact_payload()))
    assert counts["decided"] == 5
    assert s.scalar(select(func.count()).select_from(AuditDecision)) == 5
    t2 = {r.stage: r.outcome for r in s.scalars(select(StageResult).where(StageResult.alloc_id == "alloc_T2_v1"))}
    assert t2 == {"ann": "error_made", "qc": "error_corrected", "sqc": "correct"}
    crit = s.scalars(select(Finding).where(Finding.severity == "Critical", Finding.alloc_id == "alloc_T2_v1")).all()
    assert len(crit) == 1 and crit[0].stage == "ann" and crit[0].needs_review
    # Competitor out of stock but comment silent -> R8
    assert s.scalar(select(func.count()).select_from(Finding).where(Finding.check_id == "R8")) == 5

    # The output for the uploaded file: one row per task, latest version only
    from spark_audit import report
    tasks, findings = report.build(s, report.task_ids_in_file(export))
    assert len(tasks) == 4 and set(tasks.audit_status) == {"Audited"}
    t2 = tasks.set_index("task_id").loc["T2"]
    assert (t2.result, t2.ann_outcome, t2.qc_outcome) == ("Critical", "error_made", "error_corrected")
    assert tasks.set_index("task_id").loc["T3"].version == 2
    assert len(findings) > 0
