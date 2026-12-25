"""Read-only smoke checks against real Letterboxd/TMDB (run with `pytest -m live`)."""

import json
import os
import re

import pytest

from lbxd import config
from lbxd.letterboxd.client import DIARY_SITE_PAGE, WATCHLIST_SITE_PAGE
from lbxd.tmdb import TmdbClient


def test_search_seven_samurai(public_client):
    movies = public_client.search("seven samurai")
    assert "seven-samurai" in [m.slug for m in movies]


def test_movie_page_has_tmdb_346(public_client):
    movie = public_client.get_movie("seven-samurai")
    assert movie.tmdb_id == 346
    assert movie.title == "Seven Samurai"


def test_short_link_redirects_to_movie(public_client):
    assert public_client.resolve_slug("https://boxd.it/2axi")


def test_tmdb_id_resolves_to_slug(public_client):
    assert public_client.resolve_tmdb_id(346) == "seven-samurai"


def test_login_and_first_list_pages(authed_client):
    # no explicit login(): the session-scoped client logs in on its first authed request
    watchlist = authed_client.watchlist_list(limit=1)
    diary = authed_client.diary_list(limit=1)
    # an empty account legitimately yields empty lists; otherwise fields must parse
    assert len(watchlist) <= 1 and len(diary) <= 1
    assert authed_client.session_path is not None and authed_client.session_path.exists()
    for movie in watchlist:
        assert movie.slug and movie.title and movie.url.endswith(f"/film/{movie.slug}/")
    for entry in diary:
        assert entry.movie.slug and entry.movie.title
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.watched_on or "")
        assert entry.rating is None or 0.5 <= entry.rating <= 5.0


def test_watchlist_list_parses_movies(authed_client):
    movies = authed_client.watchlist_list(limit=5)
    assert all(m.slug and m.title for m in movies)
    assert all(m.year is None or 1850 < m.year < 2200 for m in movies)


def test_site_pages_have_the_expected_size(authed_client):
    # later list pages use these sizes to guess where an item is: a wrong one costs requests
    lists = [
        (authed_client._watchlist_site_page(1), WATCHLIST_SITE_PAGE),
        (authed_client._diary_site_page(1, None), DIARY_SITE_PAGE),
    ]
    sizes = [(len(items), expected) for (items, more), expected in lists if more]
    if not sizes:
        pytest.skip("both lists fit on one site page")
    assert all(found == expected for found, expected in sizes), sizes


def test_cloudflare_cookies_are_cached(authed_client, capsys):
    """Informational: report whether Cloudflare cookies are set and persisted. Never fails."""
    try:
        authed_client.watchlist_list(limit=1)  # a later request, after the cookies were issued
    except Exception as exc:  # informational: a failing request must not fail the check
        with capsys.disabled():
            print(f"cloudflare cookies: request failed ({type(exc).__name__})")
        return
    names = {c["name"] for c in authed_client._cookie_records()}
    interesting = sorted(names & {"__cf_bm", "cf_clearance"})
    if not interesting:
        with capsys.disabled():
            print("cloudflare cookies: none set")
        return
    try:
        cached = json.loads(authed_client.session_path.read_text())
        saved = {c.get("name") for c in cached.get("cookies", [])}
    except (OSError, ValueError, AttributeError):
        saved = set()
    with capsys.disabled():
        for name in interesting:
            print(f"cloudflare cookie {name}: set, in session.json: {name in saved}")


@pytest.fixture
def tmdb() -> TmdbClient:
    if not os.environ.get(config.TMDB_KEY_VAR, "").strip():
        pytest.skip("TMDB_API_KEY not set")
    return TmdbClient()


def test_tmdb_movie(tmdb):
    assert tmdb.movie(346)["title"] == "Seven Samurai"


def test_tmdb_recommendations(tmdb):
    assert tmdb.recommendations(346)
