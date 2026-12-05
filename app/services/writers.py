"""Sync file writers shared by the API small path and the worker.

Callers in async code run these through asyncio.to_thread."""

import csv
import io
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import IO, Protocol

from openpyxl import Workbook

from app.services.query import HEADERS

CSV_MIME = "text/csv"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MIME = {"csv": CSV_MIME, "xlsx": XLSX_MIME}


def csv_row(row: Sequence) -> list:
    out = []
    for v in row:
        if isinstance(v, datetime):
            v = v.isoformat()
        elif hasattr(v, "value"):  # enum
            v = v.value
        out.append(v)
    return out


def xlsx_row(row: Sequence) -> list:
    out = []
    for v in row:
        if isinstance(v, datetime):
            # Excel has no timezone support; write naive UTC.
            if v.tzinfo is not None:
                v = v.astimezone(UTC)
            v = v.replace(tzinfo=None)
        elif hasattr(v, "value"):
            v = v.value
        out.append(v)
    return out


class Writer(Protocol):
    def header(self) -> None: ...
    def rows(self, batch: Iterable[Sequence]) -> None: ...
    def close(self) -> None: ...


class CsvWriter:
    def __init__(self, fh: IO[bytes]):
        self._text = io.TextIOWrapper(fh, encoding="utf-8", newline="")
        self._w = csv.writer(self._text)

    def header(self) -> None:
        self._w.writerow(HEADERS)

    def rows(self, batch: Iterable[Sequence]) -> None:
        self._w.writerows(csv_row(r) for r in batch)

    def close(self) -> None:
        self._text.flush()
        self._text.detach()  # leave the underlying handle to its owner


class XlsxWriter:
    def __init__(self, fh: IO[bytes]):
        self._fh = fh
        self._wb = Workbook(write_only=True)
        self._ws = self._wb.create_sheet("orders")

    def header(self) -> None:
        self._ws.append(HEADERS)

    def rows(self, batch: Iterable[Sequence]) -> None:
        for r in batch:
            self._ws.append(xlsx_row(r))

    def close(self) -> None:
        self._wb.save(self._fh)


def make_writer(fmt: str, fh: IO[bytes]) -> Writer:
    fmt = getattr(fmt, "value", fmt)
    if fmt == "csv":
        return CsvWriter(fh)
    if fmt == "xlsx":
        return XlsxWriter(fh)
    raise ValueError(f"unknown format {fmt!r}")
