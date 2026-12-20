"""Cross-platform advisory file locking (flock on POSIX, msvcrt byte locks on Windows)."""

from __future__ import annotations

import contextlib
import io
import time
from collections.abc import Iterator
from pathlib import Path

from lbx.output import LbxError

try:
    import fcntl
except ImportError:  # pragma: no cover - not on POSIX
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # pragma: no cover - not on Windows
    msvcrt = None  # type: ignore[assignment]

LOCK_TIMEOUT = 60.0  # seconds to wait for the lock where only non-blocking locks exist


def lock(handle: io.TextIOWrapper, *, exclusive: bool) -> None:
    """Take the lock on an open lock file (blocking)."""
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return
    if msvcrt is not None:  # no shared locks here: readers take it exclusively
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise LbxError("Timed out waiting for a lock file") from None
                time.sleep(0.05)
    raise LbxError("File locking is not available on this platform")


def unlock(handle: io.TextIOWrapper) -> None:
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def locked(path: Path, *, exclusive: bool = True) -> Iterator[None]:
    """Hold an advisory lock on the file `path` (created, with its directory, if missing)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as handle:
        lock(handle, exclusive=exclusive)
        try:
            yield
        finally:
            unlock(handle)
