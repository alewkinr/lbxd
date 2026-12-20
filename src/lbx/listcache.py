"""Per-account cache of the parsed watchlist and diary (`lists/<name>.json`).

Reads are served from it for `TTL` seconds. Writes made through lbx update it, so it stays
right after `watchlist add/remove` and `diary add`. Every write also bumps a `generation`;
a live fetch that started before the bump is not stored (it may predate the write).
All access is read-modify-write under a file lock, with an atomic replace. A missing or
corrupt file is a miss; callers treat any `OSError`/`LbxError` as "no cache".
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lbx import filelock

TTL = 15 * 60  # seconds
VERSION = 1
WATCHLIST = "watchlist"
DIARY = "diary"


def _now() -> float:
    return time.time()


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ListRead[T]:
    """Up to `limit + 1` items plus where they came from and when the data was fetched."""

    items: list[T]
    source: str  # "live" | "cache" | "export"
    as_of: str


def _entry_date(item: dict[str, Any]) -> str | None:
    value = item.get("watched_on")
    return value if isinstance(value, str) else None


class ListCache:
    """One cached list. `items` are the JSON forms (`to_dict`), newest first."""

    def __init__(self, account_dir: Path, name: str):
        self._path = account_dir / "lists" / f"{name}.json"
        self._lock = account_dir / "lists" / f"{name}.lock"

    # file access (callers hold the lock)

    def _load(self) -> dict[str, Any]:
        """The stored state; a missing, corrupt or wrong-version file is an empty one."""
        empty: dict[str, Any] = {"generation": 0, "fetched_at": 0.0, "items": []}
        try:
            data = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return empty
        if not isinstance(data, dict) or data.get("version") != VERSION:
            return empty
        generation = data.get("generation")
        fetched_at = data.get("fetched_at")
        items = data.get("items")
        since = data.get("since")
        ok = (
            isinstance(generation, int)
            and not isinstance(generation, bool)
            and isinstance(fetched_at, int | float)
            and isinstance(items, list)
            and all(isinstance(i, dict) for i in items)
            and (since is None or isinstance(since, str))
        )
        if not ok:
            return empty
        return {
            "generation": generation,
            "fetched_at": float(fetched_at),
            "complete": data.get("complete") is True,
            "since": since,
            "items": items,
        }

    def _save(self, state: dict[str, Any]) -> None:
        payload = {"version": VERSION, **state}
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(self._path)

    def _update(self, state: dict[str, Any]) -> None:
        self._save({**state, "generation": state["generation"] + 1})

    # reads

    def generation(self) -> int:
        with filelock.locked(self._lock, exclusive=False):
            return int(self._load()["generation"])

    def fetched_at(self) -> float | None:
        """When the stored data was fetched (None when nothing is stored)."""
        with filelock.locked(self._lock, exclusive=False):
            state = self._load()
        return state["fetched_at"] if state["fetched_at"] > 0 else None

    def serve(
        self, want: int, since: str | None = None, *, now: float | None = None
    ) -> tuple[list[dict[str, Any]], float] | None:
        """Up to `want` items (those on/after `since`) and their fetch time, or None.

        A complete list serves any request. A prefix serves a request only when it holds
        `want` matching items (so the caller can still tell the list was cut), when an
        older entry proves the `since` boundary, or when a `--since` read already covered
        `since`.
        """
        current = _now() if now is None else now
        with filelock.locked(self._lock, exclusive=False):
            state = self._load()
        fetched_at = state["fetched_at"]
        if fetched_at <= 0 or current - fetched_at > TTL or current < fetched_at:
            return None
        items: list[dict[str, Any]] = state["items"]
        boundary = False
        if since is not None:
            kept: list[dict[str, Any]] = []
            for item in items:
                date = _entry_date(item)
                if date and date < since:
                    boundary = True
                    break
                kept.append(item)
            items = kept
        covered = since is not None and state["since"] is not None and since >= state["since"]
        if state["complete"] or boundary or covered or len(items) >= want:
            return items[:want], fetched_at
        return None

    # writes

    def store(
        self,
        items: list[dict[str, Any]],
        *,
        complete: bool,
        since: str | None,
        generation: int,
        fetched_at: float | None = None,
    ) -> bool:
        """Store a live read unless a write superseded it (generation changed)."""
        with filelock.locked(self._lock):
            state = self._load()
            if state["generation"] != generation:
                return False
            self._save(
                {
                    "generation": generation,
                    "fetched_at": _now() if fetched_at is None else fetched_at,
                    "complete": complete,
                    "since": since,
                    "items": items,
                }
            )
            return True

    def prepend(self, item: dict[str, Any], key: str = "slug") -> None:
        """Write-through for an added movie: first in the list, no duplicate."""
        with filelock.locked(self._lock):
            state = self._load()
            state["items"] = [item] + [i for i in state["items"] if i.get(key) != item.get(key)]
            self._update(state)

    def remove(self, value: str, key: str = "slug") -> None:
        """Write-through for a removed movie."""
        with filelock.locked(self._lock):
            state = self._load()
            state["items"] = [i for i in state["items"] if i.get(key) != value]
            self._update(state)

    def drop(self) -> None:
        """Forget the stored list (the generation still moves on)."""
        with filelock.locked(self._lock):
            state = self._load()
            self._update(
                {
                    "generation": state["generation"],
                    "fetched_at": 0.0,
                    "complete": False,
                    "since": None,
                    "items": [],
                }
            )
