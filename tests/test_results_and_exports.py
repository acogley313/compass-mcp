"""Tests for truncation reporting, partial exports, Excel text and the release zip.

No network: a fake client stands in for Compass and CSD.
Run:  python -m pytest tests/
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
import xlsxwriter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from compass_client import CompassClient  # noqa: E402
from excel_writer import SplitXlsxWriter  # noqa: E402
from exporter import CompassExporter  # noqa: E402

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class FakeClient(CompassClient):
    """Serves *total* rows, failing once *fail_at* rows have been read."""

    def __init__(self, total, row_count="same", fail_at=None, empty_at=None):
        self.empty_at = empty_at
        self.total = total
        self.reported = total if row_count == "same" else row_count
        self.fail_at = fail_at

    def submit(self, sql):
        return "q1"

    def wait_for_finish(self, query_id, **kwargs):
        return {"status": "FINISHED", "rowCount": self.reported}

    def result_page(self, query_id, offset, limit):
        if self.fail_at is not None and offset >= self.fail_at:
            raise RuntimeError("job expired")
        if self.empty_at is not None and offset >= self.empty_at:
            return []
        return [{"n": i} for i in range(offset, min(self.total, offset + limit))]

    def csd_fetch_where_page(self, table, where, restart, batch_size, operator, company):
        offset = int(restart or 0)
        rows = self.result_page("", offset, batch_size)
        end = offset + len(rows)
        return {"rows": rows, "restart_row_id": str(end) if end < self.total else None}


def sheet(path) -> ElementTree.Element:
    with zipfile.ZipFile(path) as z:
        return ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml"))


def data_rows(path) -> int:
    return len(sheet(path).findall(f".//{NS}row")) - 1


# --- truncation ---------------------------------------------------------------

@pytest.mark.parametrize("tool,attr", [
    (server.query_compass, "_compass_prod"),
    (server.query_compass_trn, "_compass_trn"),
])
@pytest.mark.parametrize("total,reported,truncated", [
    (50, "same", True),
    (10, "same", False),
    (3, "same", False),
    (0, "same", False),
    (50, "50", True),
    (50, None, True),   # no total from Compass: a full page may not be everything
    (3, None, False),
])
def test_query_reports_truncation(monkeypatch, tool, attr, total, reported, truncated):
    monkeypatch.setattr(server, attr, FakeClient(total, reported))
    res = tool("select 1", max_rows=10)
    assert res["row_count"] == min(total, 10)
    assert res["truncated"] is truncated
    assert res["total_row_count"] == (None if reported is None else total)


# --- failed exports -------------------------------------------------------------

@pytest.fixture
def downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(server.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CSD_OPERATOR_INIT", "AC01")
    d = tmp_path / "Downloads"
    d.mkdir()
    return d


def run_export(monkeypatch, kind, client, rows_per_file):
    if kind == "csd":
        monkeypatch.setattr(server, "_compass_prod", client)
        return server.export_csd_to_excel("icsw", filename="out", rows_per_file=rows_per_file)
    exporter = CompassExporter()
    exporter._client = client
    monkeypatch.setattr(server, "_exporter_prod", exporter)
    return server.export_compass_to_excel("select 1", filename="out", rows_per_file=rows_per_file)


# One page is 25,000 rows for Compass and 2,000 for CSD.
@pytest.mark.parametrize("kind,page", [("compass", 25_000), ("csd", 2_000)])
def test_failed_export_keeps_readable_partial_files(monkeypatch, downloads, kind, page):
    earlier = [downloads / n for n in ("out.xlsx", "out_part1.xlsx", "out_part2.xlsx")]
    for f in earlier:
        f.write_text("earlier good export")
    res = run_export(monkeypatch, kind, FakeClient(page * 2, fail_at=page), page - 1)
    assert res["error"] == "export_failed" and res["partial"] is True
    assert "job expired" in res["message"]
    assert res["row_count"] == page
    assert [Path(f).name for f in res["files"]] == ["out_incomplete_part1.xlsx", "out_incomplete_part2.xlsx"]
    assert [data_rows(f) for f in res["files"]] == [page - 1, 1]
    assert all(f.read_text() == "earlier good export" for f in earlier)


@pytest.mark.parametrize("kind", ["compass", "csd"])
def test_failure_before_any_rows_is_not_partial(monkeypatch, downloads, kind):
    res = run_export(monkeypatch, kind, FakeClient(10, fail_at=0), 1000)
    assert res == {"error": "export_failed", "message": "job expired"}
    assert list(downloads.iterdir()) == []


@pytest.mark.parametrize("kind", ["compass", "csd"])
def test_successful_export_gets_the_clean_name(monkeypatch, downloads, kind):
    res = run_export(monkeypatch, kind, FakeClient(10), 1000)
    assert "error" not in res
    assert [p.name for p in downloads.iterdir()] == ["out.xlsx"]
    assert data_rows(downloads / "out.xlsx") == 10


@pytest.mark.parametrize("kind", ["compass", "csd"])
def test_successful_split_export_names(monkeypatch, downloads, kind):
    (downloads / "out_part1.xlsx").write_text("older export")
    res = run_export(monkeypatch, kind, FakeClient(1500), 1000)
    assert [Path(f).name for f in res["files"]] == ["out_part1.xlsx", "out_part2.xlsx"]
    assert sorted(p.name for p in downloads.iterdir()) == ["out_part1.xlsx", "out_part2.xlsx"]
    assert [data_rows(f) for f in res["files"]] == [1000, 500]


@pytest.mark.parametrize("name,rows,expected", [
    ("sales 12.28", 1, ["sales 12.28.xlsx"]),
    ("sales 12.28", 1500, ["sales 12.28_part1.xlsx", "sales 12.28_part2.xlsx"]),
    ("report.xlsx", 1, ["report.xlsx"]),
    ("report.XLSX", 1500, ["report_part1.xlsx", "report_part2.xlsx"]),
])
def test_dots_in_the_file_name(tmp_path, name, rows, expected):
    w = SplitXlsxWriter(tmp_path / name, ["n"], 1000)
    w.write_rows([[i] for i in range(rows)])
    assert [p.name for p in w.close()] == expected
    assert sorted(p.name for p in tmp_path.iterdir()) == expected


def test_empty_page_before_the_end_is_a_failure(monkeypatch, downloads):
    res = run_export(monkeypatch, "compass", FakeClient(50_000, empty_at=25_000), 100_000)
    assert res["partial"] is True and res["row_count"] == 25_000
    assert "offset 25000" in res["message"]


def fail_save_of(monkeypatch, part):
    """Make saving file number *part* fail, as a full disk would."""
    real = xlsxwriter.Workbook.close

    def close(self):
        if self.filename.endswith(f"_part{part}.xlsx"):
            raise OSError("disk full")
        real(self)
    monkeypatch.setattr(xlsxwriter.Workbook, "close", close)


@pytest.mark.parametrize("kind", ["compass", "csd"])
@pytest.mark.parametrize("total", [2000, 2500])  # part 2 is the last file / a middle one
def test_failed_save_lists_only_saved_files(monkeypatch, downloads, kind, total):
    fail_save_of(monkeypatch, 2)
    res = run_export(monkeypatch, kind, FakeClient(total), 1000)
    assert "disk full" in res["message"]
    assert [Path(f).name for f in res["files"]] == ["out_incomplete_part1.xlsx"]
    assert res["row_count"] == 1000


def test_failed_save_does_not_hide_the_original_error(monkeypatch, downloads):
    fail_save_of(monkeypatch, 2)
    res = run_export(monkeypatch, "compass", FakeClient(50_000, fail_at=25_000), 24_000)
    assert "job expired" in res["message"]
    assert res["row_count"] == 24_000 and len(res["files"]) == 1


def test_failed_rename_says_the_rows_are_all_there(monkeypatch, downloads):
    (downloads / "out.xlsx").mkdir()  # can't be replaced, like a file open in Excel
    res = run_export(monkeypatch, "compass", FakeClient(10), 1000)
    assert "every row was written" in res["message"]
    assert [Path(f).name for f in res["files"]] == ["out_incomplete_part1.xlsx"]
    assert res["row_count"] == 10


# --- Excel text -----------------------------------------------------------------

def test_text_is_written_exactly(tmp_path):
    texts = ["=1+1", "{=SUM(A1)}", "https://example.com/" + "a" * 3000, "00123", "plain"]
    w = SplitXlsxWriter(tmp_path / "t", ["=header"], 1000)
    w.write_rows([[t] for t in texts])
    root = sheet(w.close()[0])
    assert root.findall(f".//{NS}f") == []
    assert root.findall(f".//{NS}hyperlink") == []
    assert [t.text for t in root.iter(f"{NS}t")] == ["=header", *texts]


# --- release script ---------------------------------------------------------------

def test_windows_release_script_packages_committed_files_only():
    bat = (Path(__file__).resolve().parent.parent / "build-release.bat").read_text()
    assert "git archive" in bat
    assert "CreateFromDirectory" not in bat
