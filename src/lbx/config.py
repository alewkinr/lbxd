"""Configuration: credentials from environment variables and cache paths.

Nothing here runs at import time.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from platformdirs import user_cache_dir

from lbx.output import AuthError

USERNAME_VAR = "LBX_USERNAME"
PASSWORD_VAR = "LBX_PASSWORD"
TMDB_KEY_VAR = "TMDB_API_KEY"


def _require(name: str, *, strip: bool = True) -> str:
    raw = os.environ.get(name, "")
    value = raw.strip() if strip else raw
    if not value.strip():
        raise AuthError(f"Missing environment variable {name}", {"variable": name})
    return value


def get_credentials() -> tuple[str, str]:
    """Return (username, password) from LBX_USERNAME / LBX_PASSWORD."""
    # the password is used verbatim: leading/trailing spaces can be part of it
    return _require(USERNAME_VAR), _require(PASSWORD_VAR, strip=False)


def get_tmdb_key() -> str:
    """Return the TMDB API key from TMDB_API_KEY."""
    return _require(TMDB_KEY_VAR)


def cache_dir() -> Path:
    """Root cache directory (account-independent data lives here)."""
    return Path(user_cache_dir("lbx"))


def account_dir(username: str) -> Path:
    """Per-account cache directory: a readable, sanitized prefix plus a hash of the
    normalized username, so distinct usernames never share a directory."""
    normalized = username.strip().lower()
    if not normalized:
        raise AuthError("Invalid username for cache path", {"variable": USERNAME_VAR})
    prefix = re.sub(r"[^a-z0-9_-]", "_", normalized)[:32].lstrip("_") or "user"
    digest = hashlib.sha256(normalized.encode()).hexdigest()[:12]
    return cache_dir() / "accounts" / f"{prefix}-{digest}"
