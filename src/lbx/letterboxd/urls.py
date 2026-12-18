"""Letterboxd URLs: the one place that builds or reads them."""

from __future__ import annotations

import re
from urllib.parse import urlparse

BASE_URL = "https://letterboxd.com"
LOGIN_URL = BASE_URL + "/user/login.do"
SHORT_HOST = "boxd.it"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
FILM_PATH_RE = re.compile(r"/film/([^/?#]+)")
_SHORT_URI_RE = re.compile(r"boxd\.it/([A-Za-z0-9]+)")


def movie_url(slug: str) -> str:
    """Public page URL of a movie."""
    return f"{BASE_URL}/film/{slug}/"


def short_url(short_id: str) -> str:
    """boxd.it short link of a movie (or diary entry)."""
    return f"https://{SHORT_HOST}/{short_id}"


def short_id_from_uri(uri: str) -> str | None:
    """The short id in a boxd.it URI (as found in export rows); None when there is none."""
    match = _SHORT_URI_RE.search(uri)
    return match.group(1) if match else None


def slug_from_url(value: str) -> str | None:
    """Extract the slug from a slug or letterboxd.com/film URL; None for other URLs."""
    value = value.strip()
    if _SLUG_RE.match(value):
        return value
    parsed = urlparse(value if "//" in value else "//" + value)
    host = (parsed.hostname or "").lower()
    if host in ("letterboxd.com", "www.letterboxd.com"):
        m = FILM_PATH_RE.search(parsed.path)
        if m:
            return m.group(1)
    return None
