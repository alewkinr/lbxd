"""Configuration: credentials from environment variables and cache paths.

Nothing here runs at import time.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from pathlib import Path

from platformdirs import user_cache_dir

from lbxd.output import AuthError, UsageError

USERNAME_VAR = "LBXD_USERNAME"
PASSWORD_VAR = "LBXD_PASSWORD"
TMDB_KEY_VAR = "TMDB_API_KEY"


def _require(name: str, *, strip: bool = True) -> str:
    raw = os.environ.get(name, "")
    value = raw.strip() if strip else raw
    if not value.strip():
        raise AuthError(f"Environment variable {name} is not set; set it and run the command again")
    return value


def get_credentials() -> tuple[str, str]:
    """Return (username, password) from LBXD_USERNAME / LBXD_PASSWORD."""
    # the password is used verbatim: leading/trailing spaces can be part of it
    return _require(USERNAME_VAR), _require(PASSWORD_VAR, strip=False)


def get_tmdb_key() -> str:
    """Return the TMDB API key from TMDB_API_KEY."""
    return _require(TMDB_KEY_VAR)


def cache_dir() -> Path:
    """Root cache directory (account-independent data lives here)."""
    return Path(user_cache_dir("lbxd"))


def account_dir(username: str) -> Path:
    """Per-account cache directory: a readable, sanitized prefix plus a hash of the
    normalized username, so distinct usernames never share a directory."""
    normalized = username.strip().lower()
    if not normalized:
        raise AuthError(f"{USERNAME_VAR} is blank; set it to the Letterboxd username")
    prefix = re.sub(r"[^a-z0-9_-]", "_", normalized)[:32].lstrip("_") or "user"
    digest = hashlib.sha256(normalized.encode()).hexdigest()[:12]
    return cache_dir() / "accounts" / f"{prefix}-{digest}"


RATE_VAR = "LBXD_RATE"
BURST_VAR = "LBXD_BURST"
MAX_WAIT_VAR = "LBXD_MAX_WAIT"


def _number(name: str, raw: str, low: float, high: float, *, integer: bool = False) -> float:
    """Parse `raw` as a finite number in [low, high]; UsageError naming `name` otherwise."""
    kind = "an integer" if integer else "a number"
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        value = math.nan
    if not (low <= value <= high):  # also rejects nan
        raise UsageError(f"{name} must be {kind} from {low:g} to {high:g}")
    return value


def _setting(name: str, default: str, low: float, high: float, *, integer: bool = False) -> float:
    raw = os.environ.get(name, "").strip()
    return _number(name, raw or default, low, high, integer=integer)


def pacing_rate() -> float:
    """Sustained Letterboxd requests per second (LBXD_RATE, default 1.0, 0.1-5)."""
    return _setting(RATE_VAR, "1.0", 0.1, 5)


def pacing_burst() -> int:
    """Token bucket size (LBXD_BURST, default 4, 1-20)."""
    return int(_setting(BURST_VAR, "4", 1, 20, integer=True))


def validate_max_wait(raw: str | float, name: str = MAX_WAIT_VAR) -> float:
    """A throttle-wait budget in seconds, 0-3600 (UsageError otherwise)."""
    return _number(name, str(raw).strip(), 0, 3600)


def max_wait() -> float:
    """Seconds one invocation may wait out throttle cooldowns (LBXD_MAX_WAIT, default 60)."""
    return _setting(MAX_WAIT_VAR, "60", 0, 3600)
