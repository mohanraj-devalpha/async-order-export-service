"""File storage for generated exports. LocalStorage writes to a shared volume;
an S3 implementation of the same Protocol would be a drop-in."""

import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import IO, Protocol


class Storage(Protocol):
    def open_tmp(self, job_id: str, fmt: str) -> AbstractContextManager[IO[bytes]]: ...
    def finalize(self, job_id: str, fmt: str) -> None: ...
    def truncate(self, job_id: str, fmt: str) -> None: ...
    def path(self, job_id: str, fmt: str) -> str: ...
    def delete(self, path: str | None) -> None: ...


def _ext(fmt) -> str:
    return getattr(fmt, "value", fmt)


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, job_id: str, fmt: str) -> str:
        return str(self.root / f"{job_id}.{_ext(fmt)}")

    def _tmp(self, job_id: str, fmt: str) -> str:
        return self.path(job_id, fmt) + ".tmp"

    @contextmanager
    def open_tmp(self, job_id: str, fmt: str) -> Iterator[IO[bytes]]:
        with open(self._tmp(job_id, fmt), "wb") as fh:
            yield fh

    def finalize(self, job_id: str, fmt: str) -> None:
        # atomic: the download endpoint never sees a half-written file
        os.replace(self._tmp(job_id, fmt), self.path(job_id, fmt))

    def truncate(self, job_id: str, fmt: str) -> None:
        for p in (self._tmp(job_id, fmt), self.path(job_id, fmt)):
            self.delete(p)

    def delete(self, path: str | None) -> None:
        if path:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
