"""JSON output contract: statuses, errors and exit codes."""

from __future__ import annotations

import json
import sys
from enum import StrEnum
from typing import Any, NoReturn


class Status(StrEnum):
    OK = "ok"
    ADDED = "added"
    REMOVED = "removed"
    LOGGED = "logged"
    ERROR = "error"


class LbxError(Exception):
    """Base class for expected failures; carries a code and exit code."""

    code = "unexpected"
    exit_code = 1

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_payload(self) -> dict[str, Any]:
        return {
            "status": Status.ERROR.value,
            "error": {"code": self.code, "message": self.message, "details": self.details},
        }


class UsageError(LbxError):
    code = "usage"
    exit_code = 2


class AuthError(LbxError):
    code = "auth"
    exit_code = 3


class NotFoundError(LbxError):
    code = "not_found"
    exit_code = 4


class UpstreamChangedError(LbxError):
    code = "upstream_changed"
    exit_code = 5


class BlockedError(LbxError):
    code = "blocked"
    exit_code = 6


class RejectedError(LbxError):
    code = "rejected"
    exit_code = 7


def _write(stream: Any, body: dict[str, Any]) -> None:
    """One JSON line; falls back to ASCII escapes when the stream cannot encode UTF-8 text."""
    text = json.dumps(body, ensure_ascii=False)
    try:
        text.encode(getattr(stream, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        text = json.dumps(body, ensure_ascii=True)
    stream.write(text + "\n")
    stream.flush()


def emit(status: Status, payload: dict[str, Any] | None = None) -> None:
    """Print a success response as a single JSON object on stdout."""
    if status is Status.ERROR:
        raise ValueError("use fail() for errors")
    body = {"status": status.value, **(payload or {})}
    _write(sys.stdout, body)


def fail(error: LbxError) -> NoReturn:
    """Print the error JSON on stderr and exit with the error's exit code."""
    _write(sys.stderr, error.to_payload())
    raise SystemExit(error.exit_code)
