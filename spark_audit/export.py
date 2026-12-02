"""Export audit results to a Google Sheet after each run.

Writes the Download Data table (input-sheet columns + audit_ columns) to one tab of a spreadsheet:
- rows are matched by alloc_id: existing rows are updated, new rows are appended, nothing is duplicated;
- rows already in the tab that this export does not cover are kept as they are;
- columns people added to the tab by hand are kept (with their values) and never overwritten;
- values are written as plain text (no formulas are evaluated), so IDs keep their exact form.

Credentials: a Google service account key file, path in .env as GOOGLE_SERVICE_ACCOUNT_FILE.
The sheet must be shared with the service account's email (Editor). Without a key, the export runs in
dry-run mode and writes the same merged table to data/exports/<tab>.csv.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config, report

KEY_COL = "alloc_id"
# Columns that give access to client screenshots (pre-signed links); left out unless asked for.
LINK_COLUMNS = ["sqc_reference_screenshots", "sqc_competitor_screenshots",
                "reference_screenshots_url", "competitor_screenshots_url"]
SETTINGS_FILE = "export_settings.json"


@dataclass
class ExportSettings:
    sheet_url: str = ""
    tab: str = "Audit Results"
    include_screenshot_links: bool = False
    auto_after_run: bool = True
    last_export: dict = field(default_factory=dict)


def _settings_path() -> Path:
    return config.DATA_DIR / SETTINGS_FILE


def load_settings() -> ExportSettings:
    p = _settings_path()
    if p.exists():
        try:
            return ExportSettings(**json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, TypeError):
            pass
    return ExportSettings()


def save_settings(s: ExportSettings) -> None:
    config.ensure_dirs()
    _settings_path().write_text(json.dumps(asdict(s), indent=2, default=str), encoding="utf-8")


def spreadsheet_id(url: str) -> str | None:
    """Accepts a full Google Sheets link or a bare spreadsheet ID."""
    url = (url or "").strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if m:
        return m.group(1)
    return url if re.fullmatch(r"[a-zA-Z0-9-_]{25,}", url) else None


def service_account_file() -> Path | None:
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = config.ROOT / p
    return p if p.exists() else None


def service_account_email() -> str | None:
    p = service_account_file()
    if not p:
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("client_email")
    except (json.JSONDecodeError, OSError):
        return None


# --------------------------------------------------------------------------------------------- merge

def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and math.isnan(v):
        return ""
    return str(v)


@dataclass
class MergeResult:
    grid: list[list[str]]
    updated: int
    added: int
    kept: int


def merge(existing: list[list[str]], header: list[str], rows: list[dict]) -> MergeResult:
    """Merge new rows into the values already in the tab (first row = header)."""
    old_header = existing[0] if existing else []
    old_rows = existing[1:] if existing else []
    if old_header and any(old_header) and KEY_COL not in old_header:
        raise ValueError(f"The tab already has data without an '{KEY_COL}' column, so rows cannot be matched. "
                         "Use an empty tab or a new tab name.")
    final_header = list(old_header) + [c for c in header if c not in old_header]
    if KEY_COL not in final_header:
        raise ValueError(f"The tab has a header row without an '{KEY_COL}' column, so rows cannot be matched. "
                         "Use an empty tab or a new tab name.")
    pos = {c: i for i, c in enumerate(final_header)}
    key_i = pos[KEY_COL]

    grid: list[list[str]] = []
    index: dict[str, int] = {}
    for r in old_rows:
        r = list(r) + [""] * (len(final_header) - len(r))
        if r[key_i]:
            index[r[key_i]] = len(grid)
        grid.append(r)

    updated = added = 0
    for row in rows:
        key = _cell(row.get(KEY_COL))
        if not key:
            continue
        if key in index:
            target = grid[index[key]]
            updated += 1
        else:
            target = [""] * len(final_header)
            index[key] = len(grid)
            grid.append(target)
            added += 1
        for c in header:  # only platform columns are written; hand-added columns keep their values
            target[pos[c]] = _cell(row.get(c))
    kept = len(old_rows) - updated if old_rows else 0
    return MergeResult([final_header] + grid, updated, added, max(kept, 0))


# --------------------------------------------------------------------------------------------- writers

class GoogleSheetWriter:
    def __init__(self, spreadsheet_key: str, tab: str, key_file: Path):
        import gspread

        self._gspread = gspread
        self.client = gspread.service_account(filename=str(key_file))
        self.book = self.client.open_by_key(spreadsheet_key)
        self.tab = tab

    def read(self) -> list[list[str]]:
        try:
            self.ws = self.book.worksheet(self.tab)
        except self._gspread.exceptions.WorksheetNotFound:
            self.ws = self.book.add_worksheet(title=self.tab, rows=100, cols=26)
            return []
        return self.ws.get_all_values()

    def write(self, grid: list[list[str]]) -> str:
        rows, cols = len(grid), max(len(r) for r in grid)
        self.ws.resize(rows=max(rows, 1), cols=max(cols, 1))
        self.ws.update(values=grid, range_name="A1", value_input_option="RAW")
        self.ws.freeze(rows=1)
        return f"{self.book.url}#gid={self.ws.id}"


class LocalFileWriter:
    """Dry run: same merge, written to data/exports/<tab>.csv."""

    def __init__(self, tab: str):
        safe = re.sub(r"[^\w\- ]", "_", tab).strip() or "Audit Results"
        self.path = config.DATA_DIR / "exports" / f"{safe}.csv"

    def read(self) -> list[list[str]]:
        if not self.path.exists():
            return []
        with open(self.path, encoding="utf-8-sig", newline="") as fh:
            return list(csv.reader(fh))

    def write(self, grid: list[list[str]]) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8-sig", newline="") as fh:
            csv.writer(fh).writerows(grid)
        return str(self.path)


# --------------------------------------------------------------------------------------------- export

def export_now(session, settings: ExportSettings | None = None) -> dict:
    """Write every task version's audit result to the configured tab. Never raises: returns a status dict."""
    settings = settings or load_settings()
    started = datetime.now(timezone.utc)
    status: dict = {"at": started.strftime("%Y-%m-%d %H:%M UTC"), "tab": settings.tab}
    try:
        table, input_cols = report.full_export(session, latest_only=False)
        header = input_cols + report.AUDIT_COLUMNS
        if not settings.include_screenshot_links:
            header = [c for c in header if c not in LINK_COLUMNS]
        rows = table.to_dict(orient="records")

        key_file = service_account_file()
        sheet_key = spreadsheet_id(settings.sheet_url)
        if key_file and sheet_key:
            writer, mode = GoogleSheetWriter(sheet_key, settings.tab, key_file), "google_sheet"
        else:
            writer, mode = LocalFileWriter(settings.tab), "dry_run"
            if not sheet_key:
                status["note"] = "No valid sheet link set; wrote to a local file instead."
            else:
                status["note"] = "No service account key configured; wrote to a local file instead."

        result = merge(writer.read(), header, rows)
        status.update({"ok": True, "mode": mode, "destination": writer.write(result.grid),
                       "rows_updated": result.updated, "rows_added": result.added,
                       "rows_kept": result.kept, "columns": len(result.grid[0])})
    except Exception as exc:  # noqa: BLE001 - reported to the user; the audit run itself is not affected
        status.update({"ok": False, "error": _explain(exc)})
    settings.last_export = status
    save_settings(settings)
    return status


def _explain(exc: Exception) -> str:
    name = type(exc).__name__
    text = str(exc)
    email = service_account_email()
    if name in ("SpreadsheetNotFound", "PermissionError") or "403" in text or "PERMISSION_DENIED" in text:
        who = f" ({email})" if email else ""
        return f"No access to the sheet. Share it with the service account{who} as Editor, then export again."
    if name == "SpreadsheetNotFound" or "404" in text:
        return "Sheet not found. Check the link."
    return f"{name}: {text[:300]}"
