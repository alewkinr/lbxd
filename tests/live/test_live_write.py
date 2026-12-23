"""Write smoke check: watchlist add then remove. Needs LBXD_LIVE_WRITE=1 and credentials.

Diary add is never exercised here because it creates a real diary entry.

State is verified twice: through `lbxd`'s watchlist parser and through a raw scan of the
page HTML that shares no code with it, so a parser regression can neither hide a leftover
movie nor pass the restoration check by itself.
"""

import os
import re
from urllib.parse import quote

import pytest

from lbxd.letterboxd.parsers import parse_watchlist_page

CANDIDATES = ["seven-samurai", "ikiru", "rashomon", "stalker", "persona", "playtime"]
_SLUG_ATTR = re.compile(r"""data-item-slug=["']([^"']+)["']""")
_NEXT_LINK = re.compile(r"""<a[^>]*class=["'][^"']*\bnext\b""")


MAX_PAGES = 200


def watchlist_state(client) -> tuple[set[str], set[str], bool]:
    """(raw scan slugs, parser slugs, complete) from one fetch of each watchlist page: both
    read the same HTML, so they can only disagree because of the parser. `complete` is True
    only when every page was read to a last page on which the parser and the raw scan agree
    that there is no next page; any doubt (disagreement, page cap) makes it False."""
    raw: set[str] = set()
    parsed: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        res = client._authed_page(f"/{quote(client.username, safe='')}/watchlist/page/{page}/", "x")
        found = set(_SLUG_ATTR.findall(res.text))
        raw |= found
        movies, has_next = parse_watchlist_page(res.text)
        parsed |= {m.slug for m in movies}
        raw_next = bool(_NEXT_LINK.search(res.text))
        if raw_next != has_next:
            return raw, parsed, False  # pagination markup the two readers see differently
        if not has_next:
            # a last page without movies is an unreadable page, not proof of the end
            return raw, parsed, bool(found) and bool(movies)
        if not found:
            return raw, parsed, False  # a "next" page with no movies: do not trust the scan
    return raw, parsed, False


@pytest.fixture
def watchlist_slot(authed_client):
    """Yield a slug not on the watchlist; teardown removes it and checks the start state.

    Nothing is written unless the start-state scan was complete, so the teardown can only
    ever remove the slug this test added."""
    if os.environ.get("LBXD_LIVE_WRITE") != "1":
        pytest.skip("LBXD_LIVE_WRITE=1 not set")
    start, parsed, complete = watchlist_state(authed_client)
    if not complete:
        pytest.skip("watchlist scan incomplete: refusing to write against an unknown state")
    if not start or not parsed:
        # an empty result is indistinguishable from renamed markup on a populated page
        pytest.skip("watchlist scan found no movie: start state cannot be established")
    # fail before any write when the parser and the raw scan disagree about the start state
    assert parsed == start, "watchlist parser disagrees with page"
    slug = next((s for s in CANDIDATES if s not in start), None)
    if slug is None:
        pytest.skip("every candidate movie is already on the watchlist")
    try:
        yield slug
    finally:
        problems: list[str] = []
        try:  # removal first: the slug was not on the (completely scanned) start list
            authed_client.watchlist_remove(slug)
        except Exception as exc:  # block, timeout, exhausted budget ...
            problems.append(f"removal failed ({type(exc).__name__})")
        try:
            end, _, end_complete = watchlist_state(authed_client)
            if not end_complete:
                problems.append("end-state scan incomplete")
            elif end != start:
                problems.append("watchlist not restored to its starting state")
        except Exception as exc:
            problems.append(f"verification failed ({type(exc).__name__})")
        if problems:
            pytest.fail(
                f"cleanup incomplete, '{slug}' may remain on the watchlist: " + "; ".join(problems)
            )


def test_watchlist_add_then_remove(authed_client, watchlist_slot):
    authed_client.watchlist_add(watchlist_slot)
    raw, parsed, _ = watchlist_state(authed_client)
    assert watchlist_slot in raw
    assert watchlist_slot in parsed
    authed_client.watchlist_remove(watchlist_slot)
    raw, parsed, _ = watchlist_state(authed_client)
    assert watchlist_slot not in raw
    assert watchlist_slot not in parsed
