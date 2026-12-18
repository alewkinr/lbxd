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

CANDIDATES = ["seven-samurai", "ikiru", "rashomon", "stalker", "persona", "playtime"]
_SLUG_ATTR = re.compile(r"""data-item-slug=["']([^"']+)["']""")
_NEXT_LINK = re.compile(r"""<a[^>]*class=["'][^"']*\bnext\b""")


def raw_watchlist_slugs(client) -> set[str]:
    """Slugs on the watchlist read straight from the pages' HTML (no lbx parsing)."""
    slugs: set[str] = set()
    page = 1
    while True:
        res = client._authed_page(f"/{quote(client.username, safe='')}/watchlist/page/{page}/", "x")
        found = set(_SLUG_ATTR.findall(res.text))
        slugs |= found
        if not found or not _NEXT_LINK.search(res.text):
            return slugs
        page += 1


def parsed_watchlist_slugs(client) -> set[str]:
    return {m.slug for m in client.watchlist_list()}


@pytest.fixture
def watchlist_slot(authed_client):
    """Yield a slug not on the watchlist; teardown removes it and checks the start state."""
    if os.environ.get("LBX_LIVE_WRITE") != "1":
        pytest.skip("LBX_LIVE_WRITE=1 not set")
    start = raw_watchlist_slugs(authed_client)
    # fail before any write when the parser and the raw scan disagree about the start state
    assert parsed_watchlist_slugs(authed_client) == start, "watchlist parser disagrees with page"
    slug = next((s for s in CANDIDATES if s not in start), None)
    if slug is None:
        pytest.skip("every candidate movie is already on the watchlist")
    try:
        yield slug
    finally:
        if slug in raw_watchlist_slugs(authed_client):
            authed_client.watchlist_remove(slug)  # only when the test left it behind
        end = raw_watchlist_slugs(authed_client)
        assert end == start, "watchlist not restored to its starting state"


def test_watchlist_add_then_remove(authed_client, watchlist_slot):
    authed_client.watchlist_add(watchlist_slot)
    assert watchlist_slot in raw_watchlist_slugs(authed_client)
    assert watchlist_slot in parsed_watchlist_slugs(authed_client)
    authed_client.watchlist_remove(watchlist_slot)
    assert watchlist_slot not in raw_watchlist_slugs(authed_client)
    assert watchlist_slot not in parsed_watchlist_slugs(authed_client)
