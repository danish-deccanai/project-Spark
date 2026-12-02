"""Export to a results sheet: merge by alloc_id, dry-run file, settings."""
import csv

from spark_audit import config, db, export, pipeline
from test_pipeline import export as export_csv  # noqa: F401  (fixture)


def test_merge_updates_adds_and_keeps():
    existing = [["alloc_id", "audit_result", "T&Q note"],
                ["a1", "Major", "checked"],
                ["old", "Minor", "from an earlier file"]]
    rows = [{"alloc_id": "a1", "audit_result": "No Error", "audit_status": "Audited"},
            {"alloc_id": "a2", "audit_result": "Critical", "audit_status": "Audited"}]
    r = export.merge(existing, ["alloc_id", "audit_result", "audit_status"], rows)
    header, body = r.grid[0], r.grid[1:]
    assert header == ["alloc_id", "audit_result", "T&Q note", "audit_status"]
    by_key = {row[0]: row for row in body}
    assert by_key["a1"] == ["a1", "No Error", "checked", "Audited"]   # updated, hand column kept
    assert by_key["old"][:3] == ["old", "Minor", "from an earlier file"]  # untouched
    assert by_key["a2"][:2] == ["a2", "Critical"]                     # added
    assert (r.updated, r.added, r.kept) == (1, 1, 1)


def test_merge_refuses_tab_without_key_column():
    try:
        export.merge([["something", "else"]], ["alloc_id"], [{"alloc_id": "x"}])
    except ValueError as exc:
        assert "alloc_id" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_spreadsheet_id():
    url = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=0"
    assert export.spreadsheet_id(url) == "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    assert export.spreadsheet_id("not a link") is None


def test_dry_run_export_is_idempotent(export_csv, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_FILE", raising=False)
    s = db.session()
    pipeline.run_file(s, export_csv, download=False)
    settings = export.ExportSettings(sheet_url="https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit")
    first = export.export_now(s, settings)
    assert first["ok"] and first["mode"] == "dry_run" and first["rows_added"] == 5
    second = export.export_now(s, settings)
    assert second["rows_added"] == 0 and second["rows_updated"] == 5
    with open(first["destination"], encoding="utf-8-sig") as fh:
        rows = list(csv.reader(fh))
    header = rows[0]
    assert len(rows) == 6 and "audit_status" in header and "sqc_reference_screenshots" not in header
    assert export.load_settings().last_export["ok"]
