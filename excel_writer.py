"""Streaming, auto-splitting XLSX writer.

Writes rows to disk as they arrive (xlsxwriter constant_memory mode) so
exports of hundreds of thousands to millions of rows don't blow up memory.
Automatically starts a new file/part when a row limit is hit, since Excel
sheets cap out at 1,048,576 rows and huge single files are unwieldy anyway.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import xlsxwriter

# Write strings as plain text. By default xlsxwriter turns "=..." into a live
# formula and URLs into hyperlinks (dropping URLs that are too long).
WORKBOOK_OPTIONS = {
    "constant_memory": True,
    "strings_to_formulas": False,
    "strings_to_urls": False,
}

# Excel's hard per-sheet row cap (including the header row).
EXCEL_MAX_ROWS = 1_048_576


class SplitXlsxWriter:
    """Writes "<name>_incomplete_partN.xlsx" files, renamed by close().

    Until the whole export has succeeded nothing uses the final names, so a
    failed run can never replace any part of an earlier good export.
    """

    def __init__(self, base_path: Path, columns: list[str], rows_per_file: int):
        """
        base_path: full path without extension, e.g. .../Downloads/my_query
            (a trailing ".xlsx" is dropped; any other dot is part of the name)
        columns: header row, fixed for the life of this writer
        rows_per_file: max data rows per file part (auto-clamped under Excel's cap)
        """
        if base_path.suffix.lower() == ".xlsx":
            base_path = base_path.with_suffix("")
        self.base_path = base_path
        self.columns = columns
        self.rows_per_file = min(rows_per_file, EXCEL_MAX_ROWS - 1)

        self._part = 0
        self._path: Path | None = None
        self._workbook = None
        self._sheet = None
        self._row_in_file = 0
        self.total_rows_written = 0
        # Files saved to disk so far, and the data rows they hold. The file
        # currently being written isn't counted until it has been saved.
        self.files_written: list[Path] = []
        self.rows_saved = 0

        self._open_new_file()

    def _open_new_file(self):
        if self._workbook is not None:
            self._save_current()
        self._part += 1
        self._path = self.base_path.parent / f"{self.base_path.name}_incomplete_part{self._part}.xlsx"
        self._workbook = xlsxwriter.Workbook(str(self._path), WORKBOOK_OPTIONS)
        self._sheet = self._workbook.add_worksheet("data")
        for col_idx, name in enumerate(self.columns):
            self._sheet.write(0, col_idx, str(name))
        self._row_in_file = 1  # next write goes to row index 1 (row 0 is header)

    def _save_current(self):
        # Forget the workbook first: if saving fails it must not be retried or
        # counted as saved.
        workbook, self._workbook = self._workbook, None
        try:
            workbook.close()
        except Exception:
            try:
                self._path.unlink(missing_ok=True)  # an unreadable stub, if anything
            except OSError:
                pass
            raise
        self.files_written.append(self._path)
        self.rows_saved += self._row_in_file - 1

    def write_rows(self, rows: list[list[Any]]):
        for row in rows:
            if self._row_in_file - 1 >= self.rows_per_file:
                self._open_new_file()
            for col_idx, value in enumerate(row):
                self._sheet.write(self._row_in_file, col_idx, _coerce(value))
            self._row_in_file += 1
            self.total_rows_written += 1

    def close(self) -> list[Path]:
        """Save the last file, give every file its final name and return them.

        One file becomes "<name>.xlsx"; several become "<name>_partN.xlsx".
        """
        self._save_current()
        single = len(self.files_written) == 1
        for i, path in enumerate(self.files_written):
            if single:
                final = self.base_path.parent / f"{self.base_path.name}.xlsx"
            else:
                final = self.base_path.parent / f"{self.base_path.name}_part{i + 1}.xlsx"
            try:
                path.replace(final)
            except OSError as e:
                raise RuntimeError(
                    f"every row was written, but {path.name} could not be renamed to "
                    f"{final.name} (is that file open in Excel?): {e}"
                ) from e
            self.files_written[i] = final
        return self.files_written

    def abort(self) -> list[Path]:
        """Stop after a failure: save what we can and return the files kept.

        Never raises, so it can't hide the error that caused it.
        """
        if self._workbook is not None:
            try:
                self._save_current()
            except Exception:
                pass
        return self.files_written


def _coerce(value: Any) -> Any:
    """xlsxwriter chokes on non-primitive types, NaN/Inf, and overlong strings; sanitize those."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return str(value)
        return value
    if not isinstance(value, str):
        value = str(value)
    return value[:32767] if len(value) > 32767 else value
