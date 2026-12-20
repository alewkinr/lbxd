"""Write smoke check: watchlist add then remove. Needs LBX_LIVE_WRITE=1 and credentials.

Diary add is never exercised here because it creates a real diary entry.

State is verified twice: through `lbx`'s watchlist parser and through a raw scan of the
page HTML that shares no code with it, so a parser regression can neither hide a leftover
movie nor pass the restoration check by itself.
"""

import os
import re
from urllib.parse import quote

import pytest

from lbx.letterboxd.parsers import parse_watchlist_page

CANDIDATES = ["seven-samurai", "ikiru", "rashomon", "stalker", "persona", "playtime"]
_SLUG_ATTR = re.compile(r"""data-item-slug=["']([^"']+)["']""")
_NEXT_LINK = re.compile(r"""<a[^>]*class=["'][^"']*\bnext\b""")


def watchlist_state(client) -> tuple[set[str], set[str]]:
    """(raw scan slugs, parser slugs) from one fetch of each watchlist page: both read the
    same HTML, so they can only disagree because of the parser."""
    raw: set[str] = set()
    parsed: set[str] = set()
    page = 1
    while True:
        res = client._authed_page(f"/{quote(client.username, safe='')}/watchlist/page/{page}/", "x")
        found = set(_SLUG_ATTR.findall(res.text))
        raw |= found
        movies, has_next = parse_watchlist_page(res.text)
        parsed |= {m.slug for m in movies}
        if not found or not _NEXT_LINK.search(res.text):
            return raw, parsed
        page += 1


@pytest.fixture
def watchlist_slot(authed_client):
    """Yield a slug not on the watchlist; teardown removes it and checks the start state."""
    if os.environ.get("LBX_LIVE_WRITE") != "1":
        pytest.skip("LBX_LIVE_WRITE=1 not set")
    start, parsed = watchlist_state(authed_client)
    # fail before any write when the parser and the raw scan disagree about the start state
    assert parsed == start, "watchlist parser disagrees with page"
    slug = next((s for s in CANDIDATES if s not in start), None)
    if slug is None:
        pytest.skip("every candidate movie is already on the watchlist")
    try:
        yield slug
    finally:
        problems: list[str] = []
        try:  # removal first: the slug was not on the list at the start, so this is safe
            authed_client.watchlist_remove(slug)
        except Exception as exc:  # block, timeout, exhausted budget ...
            problems.append(f"removal failed ({type(exc).__name__})")
        try:
            end, _ = watchlist_state(authed_client)
            if end != start:
                problems.append("watchlist not restored to its starting state")
        except Exception as exc:
            problems.append(f"verification failed ({type(exc).__name__})")
        if problems:
            pytest.fail(
                f"cleanup incomplete, '{slug}' may remain on the watchlist: " + "; ".join(problems)
            )


def test_watchlist_add_then_remove(authed_client, watchlist_slot):
    authed_client.watchlist_add(watchlist_slot)
    raw, parsed = watchlist_state(authed_client)
    assert watchlist_slot in raw
    assert watchlist_slot in parsed
    authed_client.watchlist_remove(watchlist_slot)
    raw, parsed = watchlist_state(authed_client)
    assert watchlist_slot not in raw
    assert watchlist_slot not in parsed
