"""Shared request pacing for every `lbxd` process on this machine.

Cloudflare judges the IP, so one token bucket plus one cooldown lives in a JSON file under
the cache root (`pacing.json`, guarded by `pacing.lock`). A throttle signal (403, 429, a
challenge page, a timeout) starts a cooldown that every process respects. Nothing here
evades a block: it spaces requests out, waits when pushed back and reports how long to wait.

Persisted timestamps are wall-clock epoch seconds so the state stays meaningful across
reboots and processes.
"""

from __future__ import annotations

import json
import math
import random
import re
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

from lbxd import config, filelock
from lbxd.output import BlockedError

Kind = Literal["read", "write", "login"]

STATE_NAME = "pacing.json"
LOCK_NAME = "pacing.lock"
VERSION = 1
WRITE_SPACING = 2.0  # seconds between two writes
JITTER = 0.3  # up to 30% of one interval added to a pacing wait
COOLDOWN_BASE = 30.0  # first strike; doubles per consecutive strike
COOLDOWN_MAX = 600.0
RETRY_AFTER_CAP = 3600.0
FORGIVENESS = 300.0  # one strike forgiven per quiet 5 minutes
LOGIN_INTERVAL = 300.0
EPSILON = 1e-6  # float slack: a wait that ends a hair short of a token must not spin
RELOGIN_FLOOR = 30.0  # an expired-session re-login may not follow another login within this
MAX_STRIKES = 10  # the cooldown is capped long before this; it only bounds the exponent

_DELAY_SECONDS = re.compile(r"[+-]?\d+(\.\d+)?")


class Budget:
    """How many seconds one invocation may still spend waiting out throttle cooldowns.

    Ordinary pacing waits are never charged to it."""

    def __init__(self, seconds: float):
        self.seconds = max(0.0, float(seconds))
        self.charged = 0.0

    def remaining(self) -> float:
        return max(0.0, self.seconds - self.charged)

    def charge(self, seconds: float) -> None:
        self.charged += max(0.0, seconds)


def parse_retry_after(value: str | None, now: float) -> float | None:
    """A Retry-After header (delay-seconds or HTTP-date) as seconds to wait.

    `now` is epoch seconds. Malformed values give None; negative or past ones give 0."""
    if value is None:
        return None
    text = value.strip()
    if _DELAY_SECONDS.fullmatch(text):
        return max(0.0, float(text))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - now)


def _seconds(wait: float) -> int:
    return max(1, math.ceil(wait))


class Pacer:
    """Token bucket, write spacing, cooldown and login gate over one shared state file."""

    def __init__(
        self,
        directory: Path,
        *,
        rate: float | None = None,
        burst: int | None = None,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
    ):
        self.directory = directory
        self.rate = config.pacing_rate() if rate is None else rate
        self.burst = config.pacing_burst() if burst is None else burst
        self._wall = wall
        self._sleep = sleep
        self._rng = rng
        self._logged_in = False  # this process already sent a login

    # state file

    def _fresh(self, now: float) -> dict[str, Any]:
        return {
            "version": VERSION,
            "tokens": float(self.burst),
            "refilled_at": now,
            "cooldown_until": 0.0,
            "strikes": 0,
            "last_signal_at": 0.0,
            "last_write_at": 0.0,
            "logins": {},
        }

    def _load(self, now: float) -> dict[str, Any]:
        try:
            raw = json.loads((self.directory / STATE_NAME).read_text())
            if not isinstance(raw, dict) or raw.get("version") != VERSION:
                raise ValueError("version")
            state = self._fresh(now)
            for key in ("tokens", "refilled_at", "cooldown_until", "last_signal_at"):
                state[key] = float(raw[key])
            state["last_write_at"] = float(raw["last_write_at"])
            state["strikes"] = int(raw["strikes"])
            logins = raw["logins"]
            if not isinstance(logins, dict):
                raise ValueError("logins")
            state["logins"] = {str(k): float(v) for k, v in logins.items()}
            numbers = [state[k] for k in state if k not in ("version", "logins")]
            numbers += state["logins"].values()
            if not all(math.isfinite(n) for n in numbers):
                raise ValueError("non-finite")
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return self._fresh(now)
        state["strikes"] = min(max(0, state["strikes"]), MAX_STRIKES)
        state["tokens"] = min(max(0.0, state["tokens"]), float(self.burst))
        # a clock set far ahead must not park every process for good
        state["cooldown_until"] = min(state["cooldown_until"], now + RETRY_AFTER_CAP)
        # the same for a write or login stamped in the future (clock stepped back)
        state["last_write_at"] = min(state["last_write_at"], now)
        state["logins"] = {k: min(v, now) for k, v in state["logins"].items()}
        return state

    def _save(self, state: dict[str, Any]) -> None:
        filelock.atomic_write(self.directory / STATE_NAME, json.dumps(state))

    def _locked(self) -> AbstractContextManager[None]:
        return filelock.locked(self.directory / LOCK_NAME, exclusive=True)

    # model

    def _advance(self, state: dict[str, Any], now: float) -> None:
        """Forgive strikes by elapsed quiet time, then refill the bucket."""
        if state["strikes"] > 0:
            forgiven = int(max(0.0, now - state["last_signal_at"]) // FORGIVENESS)
            if forgiven:
                state["strikes"] = max(0, state["strikes"] - forgiven)
                state["last_signal_at"] += forgiven * FORGIVENESS
        rate = self._effective_rate(state)
        # no refill while a cooldown runs: the bucket starts empty when it ends
        elapsed = max(0.0, now - max(state["refilled_at"], state["cooldown_until"]))
        state["tokens"] = min(float(self.burst), state["tokens"] + elapsed * rate)
        state["refilled_at"] = now

    def _effective_rate(self, state: dict[str, Any]) -> float:
        return self.rate / 2 if state["strikes"] > 0 else self.rate

    def _waits(
        self,
        state: dict[str, Any],
        kind: Kind,
        account: str | None,
        now: float,
        relogin: bool = False,
    ) -> tuple[float, float, float]:
        """(login window, cooldown, pacing) seconds still to wait, each >= 0. Pacing is
        counted from now; the bucket does not refill during a cooldown (see `_hint`)."""
        gate = 0.0
        if kind == "login":
            last = state["logins"].get(account or "")
            if last is not None:
                gate = max(0.0, last + LOGIN_INTERVAL - now)
                since_login = LOGIN_INTERVAL - gate
                if gate > 0 and relogin and not self._logged_in:
                    # the cached session expired: one re-login per process once the floor passed
                    gate = max(0.0, RELOGIN_FLOOR - since_login)
        cooldown = max(0.0, state["cooldown_until"] - now)
        pacing = 0.0
        if state["tokens"] < 1.0 - EPSILON:
            pacing = (1.0 - state["tokens"]) / self._effective_rate(state)
        if kind == "write":
            pacing = max(pacing, state["last_write_at"] + WRITE_SPACING - now)
        return gate, cooldown, max(0.0, pacing)

    def _hint(
        self,
        state: dict[str, Any],
        kind: Kind,
        account: str | None,
        now: float,
        relogin: bool = False,
    ) -> float:
        """Seconds until the next request of `kind` could go out: the bucket only starts
        refilling once the cooldown ends, so token wait adds to it; write spacing and the
        login window run on the wall clock."""
        gate, cooldown, pacing = self._waits(state, kind, account, now, relogin)
        tokens = 0.0
        if state["tokens"] < 1.0 - EPSILON:
            tokens = (1.0 - state["tokens"]) / self._effective_rate(state)
        return max(gate, cooldown + tokens, pacing)

    # public API

    def now(self) -> float:
        """The pacer's wall clock (epoch seconds)."""
        return self._wall()

    def acquire(
        self, kind: Kind, *, budget: Budget, account: str | None, relogin: bool = False
    ) -> None:
        """Block until one request of `kind` may be sent.

        Pacing waits are slept freely; a cooldown wait is charged to `budget` and refused
        with BlockedError(retry_after_seconds) when it does not fit. A login inside the
        login window is refused, except one re-login per process for an expired session."""
        while True:
            with self._locked():
                now = self._wall()
                state = self._load(now)
                self._advance(state, now)
                self._save(state)  # persist forgiveness and refill (also after a clock step back)
                gate, cooldown, pacing = self._waits(state, kind, account, now, relogin)
                if gate > 0:
                    raise BlockedError(
                        "Too many logins in a short time; wait before logging in again",
                        {
                            "retry_after_seconds": _seconds(
                                self._hint(state, kind, account, now, relogin)
                            )
                        },
                    )
                if cooldown > budget.remaining():
                    raise BlockedError(
                        "Letterboxd is throttling requests; waiting would exceed the budget",
                        {
                            "retry_after_seconds": _seconds(
                                self._hint(state, kind, account, now, relogin)
                            )
                        },
                    )
                if cooldown > 0:
                    budget.charge(cooldown)
                    wait = cooldown
                elif pacing > 0:
                    wait = pacing + self._rng() * JITTER / self._effective_rate(state)
                else:
                    state["tokens"] = max(0.0, state["tokens"] - 1.0)
                    if kind == "write":
                        state["last_write_at"] = now
                    if kind == "login":
                        state["logins"][account or ""] = now
                        self._logged_in = True
                    self._save(state)
                    return
            self._sleep(wait)

    def report(self, signal: bool, retry_after: float | None = None) -> None:
        """Record an outcome: forgive by elapsed time, and on a throttle signal add a
        strike and extend the shared cooldown."""
        with self._locked():
            now = self._wall()
            state = self._load(now)
            if not signal and state["strikes"] == 0:
                return  # nothing to forgive: no state write after a plain success
            self._advance(state, now)
            if signal:
                state["strikes"] = min(state["strikes"] + 1, MAX_STRIKES)
                state["last_signal_at"] = now
                # the bucket must not be full when the cooldown ends: a burst is what
                # triggered the block
                state["tokens"] = 0.0
                delay = min(COOLDOWN_BASE * 2 ** (state["strikes"] - 1), COOLDOWN_MAX)
                if retry_after is not None:
                    delay = max(delay, min(retry_after, RETRY_AFTER_CAP))
                state["cooldown_until"] = max(state["cooldown_until"], now + delay)
            self._save(state)

    def cooldown_remaining(self) -> float:
        """Seconds left of the shared throttle cooldown (0 when none is active)."""
        with self._locked():
            now = self._wall()
            return max(0.0, self._load(now)["cooldown_until"] - now)

    def retry_after(self, kind: Kind, account: str | None = None, relogin: bool = False) -> float:
        """Seconds until the next attempt of `kind` could go out: the longest of the
        cooldown, the token refill, the write spacing and the login window."""
        with self._locked():
            now = self._wall()
            state = self._load(now)
            self._advance(state, now)
            return self._hint(state, kind, account, now, relogin)
