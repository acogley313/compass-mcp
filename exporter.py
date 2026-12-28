"""Orchestrates a Compass query end-to-end: submit, poll, paginate, write to
Excel, and report progress. Used by server.py's export_compass_to_excel tool.
Also holds export_csd_to_excel, the same idea for live CSD FetchWhere reads.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

from compass_client import CompassClient, DEFAULT_PAGE_SIZE, get_client, get_client_for_env
from excel_writer import SplitXlsxWriter

PREVIEW_ROWS = 50

# FetchWhere throughput is server-bound (~1-1.5k rows/s); this page size is big
# enough to amortise the per-request overhead without huge response bodies.
CSD_EXPORT_BATCH_SIZE = 2000


class PartialExportError(RuntimeError):
    """An export failed after some rows were written; the files are kept."""

    def __init__(self, cause: Exception, files: list[Path], row_count: int):
        super().__init__(
            f"{cause} (export is incomplete: the first {row_count} rows were kept in "
            f"{', '.join(str(f) for f in files)})"
        )
        self.files = [str(f) for f in files]
        self.row_count = row_count


def _keep_partial(writer: SplitXlsxWriter, cause: Exception) -> PartialExportError:
    """Close *writer* so its files are readable, and describe what was kept."""
    files = writer.close(complete=False)
    return PartialExportError(cause, files, writer.total_rows_written)


class CompassExporter:
    """One instance per app session. Holds a lazily-created CompassClient and
    tracks the currently running export so it can be cancelled."""

    def __init__(
        self,
        env_var: str = "IONAPI_FILE",
        default_name: str = "credentials.ionapi",
        base_url_env: str = "COMPASS_BASE_URL",
    ):
        self._client: CompassClient | None = None
        self._client_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._env_var = env_var
        self._default_name = default_name
        self._base_url_env = base_url_env

    def _get_client(self) -> CompassClient:
        with self._client_lock:
            if self._client is None:
                if self._env_var == "IONAPI_FILE" and self._default_name == "credentials.ionapi" and self._base_url_env == "COMPASS_BASE_URL":
                    # Use the simpler factory for production (default) case
                    self._client = get_client()
                else:
                    # Use environment-specific factory for TRN and other envs
                    self._client = get_client_for_env(
                        env_var=self._env_var,
                        default_name=self._default_name,
                        base_url_env=self._base_url_env,
                    )
            return self._client

    def cancel(self):
        self._cancel_event.set()

    def ping(self) -> dict[str, Any]:
        return self._get_client().ping()

    def preview(self, sql: str, limit: int = PREVIEW_ROWS) -> dict[str, Any]:
        """Run the query and return up to `limit` rows for an on-screen preview."""
        client = self._get_client()
        t0 = time.time()
        query_id = client.submit(sql)
        status = client.wait_for_finish(query_id, timeout=180)
        total_rows = status.get("rowCount") or 0
        columns = _columns_from_status(status)

        rows: list[list[Any]] = []
        if total_rows:
            for _, page in client.iter_all_rows(query_id, min(total_rows, limit), page_size=limit):
                if not columns and page and isinstance(page[0], dict):
                    columns = list(page[0].keys())
                rows.extend(_rows_to_values(page, columns))
                break

        return {
            "columns": columns,
            "rows": rows,
            "total_rows": total_rows,
            "elapsed_sec": round(time.time() - t0, 1),
            "query_id": query_id,
        }

    def export(
        self,
        sql: str,
        output_dir: Path,
        base_filename: str,
        rows_per_file: int,
        page_size: int = DEFAULT_PAGE_SIZE,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run the query in full, streaming results into one or more .xlsx files."""
        self._cancel_event.clear()
        client = self._get_client()

        def report(**kwargs):
            if on_progress:
                on_progress(kwargs)

        t0 = time.time()
        report(phase="submitting")
        query_id = client.submit(sql)

        report(phase="running", query_id=query_id)
        status = client.wait_for_finish(
            query_id, timeout=3600, should_cancel=self._cancel_event.is_set
        )

        total_rows = status.get("rowCount") or 0
        columns = _columns_from_status(status)

        if total_rows == 0:
            report(phase="done", rows_written=0, total_rows=0, files=[])
            return {"row_count": 0, "files": [], "elapsed_sec": round(time.time() - t0, 1)}

        writer: SplitXlsxWriter | None = None
        files: list[Path] = []
        try:
            for offset, page in client.iter_all_rows(
                query_id, total_rows, page_size=page_size, should_cancel=self._cancel_event.is_set
            ):
                if columns is None or not columns:
                    columns = list(page[0].keys()) if page and isinstance(page[0], dict) else []
                if writer is None:
                    writer = SplitXlsxWriter(output_dir / base_filename, columns, rows_per_file)
                values = _rows_to_values(page, columns)
                writer.write_rows(values)
                report(
                    phase="fetching",
                    rows_written=writer.total_rows_written,
                    total_rows=total_rows,
                    elapsed_sec=round(time.time() - t0, 1),
                    files_so_far=len(writer.files_written),
                )
        except InterruptedError:
            if writer is not None:
                files = writer.close()
            report(phase="cancelled", rows_written=writer.total_rows_written if writer else 0, files=[str(f) for f in files])
            return {
                "cancelled": True,
                "row_count": writer.total_rows_written if writer else 0,
                "files": [str(f) for f in files],
                "elapsed_sec": round(time.time() - t0, 1),
            }
        except Exception as e:
            if writer is None:
                raise
            raise _keep_partial(writer, e) from e

        if writer is not None:
            files = writer.close()

        result = {
            "row_count": writer.total_rows_written if writer else 0,
            "files": [str(f) for f in files],
            "elapsed_sec": round(time.time() - t0, 1),
        }
        report(phase="done", **result)
        return result


def _columns_from_status(status: dict[str, Any]) -> list[str]:
    cols_meta = status.get("columns")
    if isinstance(cols_meta, list):
        return [c.get("name", c) if isinstance(c, dict) else c for c in cols_meta]
    return []


def _rows_to_values(page: list[Any], columns: list[str]) -> list[list[Any]]:
    if not page:
        return []
    if isinstance(page[0], dict):
        cols = columns or list(page[0].keys())
        return [[row.get(c) for c in cols] for row in page]
    return page


def export_csd_to_excel(
    client: CompassClient,
    table: str,
    where_clause: str,
    operator: str,
    company_number: int,
    output_dir: Path,
    base_filename: str,
    rows_per_file: int,
) -> dict[str, Any]:
    """Page a full CSD FetchWhere result straight into one or more .xlsx files.

    Rows are written as each page arrives, so nothing close to the whole table
    is ever held in memory. If a page fails midway the files written so far are
    closed and kept on disk, and PartialExportError says which they are.
    """
    t0 = time.time()
    writer: SplitXlsxWriter | None = None
    columns: list[str] = []
    try:
        for batch in client.iter_csd_fetch_where(
            table,
            where_clause,
            operator,
            company_number,
            batch_size=CSD_EXPORT_BATCH_SIZE,
        ):
            if writer is None:
                columns = list(batch[0].keys())
                writer = SplitXlsxWriter(output_dir / base_filename, columns, rows_per_file)
            writer.write_rows([[row.get(c) for c in columns] for row in batch])
    except Exception as e:
        if writer is None:
            raise
        raise _keep_partial(writer, e) from e
    files = writer.close() if writer is not None else []
    return {
        "row_count": writer.total_rows_written if writer is not None else 0,
        "column_count": len(columns),
        "files": [str(f) for f in files],
        "elapsed_sec": round(time.time() - t0, 1),
    }
