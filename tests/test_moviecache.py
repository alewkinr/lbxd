import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbxd.letterboxd import LetterboxdClient
from lbxd.models import Movie
from lbxd.moviecache import MISS_TTL, MovieCache
from lbxd.output import BlockedError, NotFoundError, UpstreamChangedError

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"


class FakeClient:
    def __init__(self, tmdb_map=None, movies=None):
        self.tmdb_map = tmdb_map or {}
        self.movies = movies or {}
        self.calls = []
        self.error = None

    def get_movie(self, value):
        self.calls.append(("get_movie", value))
        if self.error is not None:
            raise self.error
        if value.startswith("https://boxd.it/"):
            value = {"2axi": "seven-samurai", "dia1": "seven-samurai"}.get(value.rsplit("/", 1)[1])
        if value not in self.movies:
            raise NotFoundError("nope")
        return self.movies[value]

    def resolve_tmdb_id(self, tmdb_id):
        self.calls.append(("resolve_tmdb_id", tmdb_id))
        return self.tmdb_map.get(tmdb_id)


def samurai(**kw):
    base = dict(
        slug="seven-samurai",
        title="Seven Samurai",
        year=1954,
        directors=["Akira Kurosawa"],
        url=MOVIE_URL,
        letterboxd_id="51716",
        tmdb_id=346,
        tmdb_category="movie",
        short_id="2axi",
    )
    return Movie(**{**base, **kw})


@pytest.fixture
def sleeps():
    return []


def make_cache(tmp_path, client, sleeps, wall=lambda: 1000.0, account="alice"):
    return MovieCache(
        client,
        tmp_path / "movies.sqlite",
        account_dir=tmp_path / "accounts" / account if account else None,
        wall=wall,
    )


def test_hits_and_misses_in_all_directions(tmp_path, sleeps):
    client = FakeClient({346: "seven-samurai"}, {"seven-samurai": samurai()})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_slug("seven-samurai").directors == ["Akira Kurosawa"]
    assert cache.by_short_id("2axi").slug == "seven-samurai"
    found = cache.by_tmdb_id(346)
    assert found.slug == "seven-samurai" and found.letterboxd_id == "51716"
    # everything above came from one page fetch plus the cache
    assert client.calls == [("get_movie", "seven-samurai")]


def test_by_short_id_and_tmdb_miss_fetch_once(tmp_path, sleeps):
    client = FakeClient({346: "seven-samurai"}, {"seven-samurai": samurai()})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_short_id("2axi").title == "Seven Samurai"
    assert cache.by_tmdb_id(346).slug == "seven-samurai"
    assert cache.by_short_id("2axi").slug == "seven-samurai"
    assert client.calls == [("get_movie", "https://boxd.it/2axi")]


def test_by_tmdb_id_resolves_then_caches(tmp_path, sleeps):
    client = FakeClient({346: "seven-samurai"}, {"seven-samurai": samurai(tmdb_id=None)})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_tmdb_id(346).slug == "seven-samurai"
    assert cache.by_tmdb_id(346).slug == "seven-samurai"
    assert [c[0] for c in client.calls] == ["resolve_tmdb_id", "get_movie"]


def test_cache_persists_across_instances(tmp_path, sleeps):
    client = FakeClient(movies={"seven-samurai": samurai()})
    make_cache(tmp_path, client, sleeps).by_slug("seven-samurai")
    again = FakeClient()
    assert make_cache(tmp_path, again, sleeps).by_slug("seven-samurai").title == "Seven Samurai"
    assert again.calls == []


def test_negative_results_cached(tmp_path, sleeps):
    client = FakeClient()
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_tmdb_id(999) is None
    assert cache.by_tmdb_id(999) is None
    assert cache.by_slug("no-such-movie") is None
    assert cache.by_slug("no-such-movie") is None
    assert cache.by_short_id("zzzz") is None
    assert cache.by_short_id("zzzz") is None
    assert len(client.calls) == 3
    # negatives survive a restart
    again = FakeClient()
    other = make_cache(tmp_path, again, sleeps)
    assert other.by_tmdb_id(999) is None
    assert again.calls == []


def test_tv_entries_skipped(tmp_path, sleeps):
    show = samurai(slug="a-show", tmdb_id=77, tmdb_category="tv", short_id="tv01")
    client = FakeClient({77: "a-show"}, {"a-show": show})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_tmdb_id(77) is None
    assert cache.by_slug("a-show").tmdb_category == "tv"
    assert cache.by_tmdb_id(77) is None
    assert client.calls.count(("resolve_tmdb_id", 77)) == 1  # the TV miss is remembered


def test_movie_without_tmdb_link_cached_by_slug(tmp_path, sleeps):
    client = FakeClient(movies={"seven-samurai": samurai(tmdb_id=None, tmdb_category=None)})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_slug("seven-samurai").tmdb_id is None
    cache.by_slug("seven-samurai")
    assert len(client.calls) == 1


def test_lookups_do_no_pacing_of_their_own(tmp_path):
    client = FakeClient(movies={"a": samurai(slug="a"), "b": samurai(slug="b", short_id="b")})
    cache = MovieCache(client, tmp_path / "m.sqlite")
    assert not hasattr(cache, "_throttle")
    cache.by_slug("a")
    cache.by_slug("b")
    assert client.calls == [("get_movie", "a"), ("get_movie", "b")]


def test_non_notfound_errors_propagate_and_are_not_cached(tmp_path, sleeps):
    client = FakeClient(movies={"seven-samurai": samurai()})
    cache = make_cache(tmp_path, client, sleeps)
    for error in (BlockedError("blocked"), UpstreamChangedError("changed")):
        client.error = error
        with pytest.raises(type(error)):
            cache.by_slug("seven-samurai")
    client.error = None
    assert cache.by_slug("seven-samurai").title == "Seven Samurai"


def test_by_short_id_when_page_has_no_short_id(tmp_path, sleeps):
    client = FakeClient(movies={"seven-samurai": samurai(short_id=None)})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_short_id("2axi").short_id == "2axi"
    assert cache.by_short_id("2axi").slug == "seven-samurai"
    assert len(client.calls) == 1


def test_non_film_short_id_is_fetched_once(tmp_path, sleeps):
    # a diary-entry short id resolves to the film page but is not the film's own id
    client = FakeClient(movies={"seven-samurai": samurai()})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.by_short_id("dia1").slug == "seven-samurai"
    assert cache.by_short_id("dia1").slug == "seven-samurai"
    assert client.calls == [("get_movie", "https://boxd.it/dia1")]
    reopened = make_cache(tmp_path, FakeClient(), sleeps)
    assert reopened.by_short_id("dia1").slug == "seven-samurai"


def test_diary_entry_ids_are_kept_per_account_and_files_are_private(tmp_path, sleeps):
    import sqlite3
    import stat

    client = FakeClient(movies={"seven-samurai": samurai()})
    make_cache(tmp_path, client, sleeps).by_short_id("dia1")
    # another account does not see alice's entry id mapping, and the shared db has none
    other = make_cache(tmp_path, FakeClient(), sleeps, account="bob")
    assert other.by_short_id("dia1") is None
    shared = sqlite3.connect(tmp_path / "movies.sqlite")
    tables = {r[0] for r in shared.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "short_ids" not in tables
    for path in (tmp_path / "movies.sqlite", tmp_path / "accounts" / "alice" / "short_ids.sqlite"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_legacy_shared_short_ids_table_is_dropped_and_permissions_tightened(tmp_path, sleeps):
    import sqlite3
    import stat

    path = tmp_path / "movies.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute("CREATE TABLE short_ids (short_id TEXT PRIMARY KEY, slug TEXT NOT NULL)")
    legacy.execute("INSERT INTO short_ids VALUES ('dia1', 'seven-samurai')")
    legacy.commit()
    legacy.close()
    path.chmod(0o644)
    cache = make_cache(tmp_path, FakeClient(), sleeps)
    assert cache.by_short_id("dia1") is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"dia1" not in path.read_bytes()


def test_misses_expire_after_ttl(tmp_path, sleeps):
    clock = {"t": 1000.0}
    client = FakeClient()
    cache = make_cache(tmp_path, client, sleeps, wall=lambda: clock["t"])
    assert cache.by_slug("late") is None
    assert cache.by_slug("late") is None
    assert len(client.calls) == 1
    clock["t"] += MISS_TTL + 1
    client.movies["late"] = samurai(slug="late")
    assert cache.by_slug("late").slug == "late"


def test_slug_for_uri(tmp_path, sleeps):
    client = FakeClient(movies={"seven-samurai": samurai()})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.slug_for_uri("https://boxd.it/2axi") == "seven-samurai"
    assert cache.slug_for_uri("https://example.com/x") is None
    assert cache.slug_for_uri("https://boxd.it/nope") is None


# --- Letterboxd client TMDB id resolution ---------------------------------------


def make_lb(routes):
    return LetterboxdClient(session=FakeSession(routes))


def test_resolve_tmdb_id_redirect():
    lb = make_lb(
        {
            ("GET", "https://letterboxd.com/tmdb/346/"): FakeResponse(
                302, headers={"location": "/film/seven-samurai/"}
            )
        }
    )
    assert lb.resolve_tmdb_id(346) == "seven-samurai"
    assert lb.session.calls[0][2]["allow_redirects"] is False


@pytest.mark.parametrize("response", [FakeResponse(404), FakeResponse(200, text="<html></html>")])
def test_resolve_tmdb_id_no_match(response):
    lb = make_lb({("GET", "https://letterboxd.com/tmdb/5/"): response})
    assert lb.resolve_tmdb_id(5) is None


def test_resolve_tmdb_id_blocked():
    from lbxd.output import BlockedError

    lb = make_lb({("GET", "https://letterboxd.com/tmdb/5/"): FakeResponse(429)})
    with pytest.raises(BlockedError):
        lb.resolve_tmdb_id(5)


def test_resolve_tmdb_id_server_error_is_not_a_miss():
    from lbxd.output import LbxdError

    lb = make_lb({("GET", "https://letterboxd.com/tmdb/5/"): FakeResponse(503)})
    with pytest.raises(LbxdError):
        lb.resolve_tmdb_id(5)


def test_cache_with_real_client_parses_movie_page(tmp_path, sleeps):
    lb = make_lb(
        {
            ("GET", MOVIE_URL): FakeResponse(200, text=load_fixture("movie_seven_samurai.html")),
            ("GET", "https://letterboxd.com/tmdb/346/"): FakeResponse(
                302, headers={"location": "/film/seven-samurai/"}
            ),
        }
    )
    cache = make_cache(tmp_path, lb, sleeps)
    movie = cache.by_tmdb_id(346)
    assert movie.slug == "seven-samurai" and movie.directors == ["Akira Kurosawa"]


def test_cached_slug_knows_shared_movies_and_account_short_ids_without_network(tmp_path, sleeps):
    client = FakeClient({}, {"seven-samurai": samurai()})
    cache = make_cache(tmp_path, client, sleeps)
    assert cache.cached_slug("2axi") is None
    assert cache.cached_slug_for_uri("https://boxd.it/2axi") is None
    cache.by_slug("seven-samurai")  # stores the movie (short id 2axi) in the shared table
    assert cache.cached_slug("2axi") == "seven-samurai"
    assert cache.cached_slug_for_uri("https://boxd.it/2axi") == "seven-samurai"
    cache._db.execute("INSERT INTO acct.short_ids VALUES ('dia1', 'seven-samurai')")
    assert cache.cached_slug("dia1") == "seven-samurai"
    assert cache.cached_slug_for_uri("https://example.com/x") is None
    assert client.calls == [("get_movie", "seven-samurai")]
