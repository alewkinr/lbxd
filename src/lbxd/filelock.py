"""Cross-platform advisory file locking (flock on POSIX, msvcrt byte locks on Windows)."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from lbxd.output import LbxdError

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
                    raise LbxdError("Timed out waiting for a lock file") from None
                time.sleep(0.05)
    raise LbxdError("File locking is not available on this platform")


def unlock(handle: io.TextIOWrapper) -> None:
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def private_dir(path: Path) -> None:
    """Create `path` and any missing parents with mode 0700 (`mkdir(parents=True)` gives
    the parents the default mode, which would expose an account directory)."""
    if path.exists():
        return
    private_dir(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)


@contextlib.contextmanager
def locked(path: Path, *, exclusive: bool = True) -> Iterator[None]:
    """Hold an advisory lock on the file `path` (created, with its directory, if missing)."""
    private_dir(path.parent)
    with path.open("a") as handle:
        lock(handle, exclusive=exclusive)
        try:
            yield
        finally:
            unlock(handle)


def atomic_write(path: Path, text: str) -> None:
    """Replace `path` with `text` atomically: a unique 0600 temp file in the same
    directory (it may hold credentials or lists), removed again if the write fails."""
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
