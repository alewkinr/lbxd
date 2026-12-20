"""The per-account list cache: serving rules, write-through and the CLI output fields."""

import json

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbx import cli, listcache
from lbx.cli import main
from lbx.letterboxd import LetterboxdClient
from lbx.listcache import ListCache
from lbx.models import DiaryEntry, Movie
from lbx.output import LbxError

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"
ADD_URL = MOVIE_URL + "add-to-watchlist/"
REMOVE_URL = MOVIE_URL + "remove-from-watchlist/"
SIDEBAR_URL = (
    "https://letterboxd.com/csi/film/seven-samurai/sidebar-user-actions/?esiAllowUser=true"
)
SAVE_URL = "https://letterboxd.com/s/save-diary-entry"
LOGIN_URL = "https://letterboxd.com/user/login.do"
WL1 = "https://letterboxd.com/alice/watchlist/page/1/"
WL2 = "https://letterboxd.com/alice/watchlist/page/2/"
DI1 = "https://letterboxd.com/alice/diary/films/page/1/"
DI2 = "https://letterboxd.com/alice/diary/films/page/2/"
DIARY_LAST_PAGE = (
    '<table class="diary-table"><tr class="diary-entry-row"><td class="col-daydate">'
    '<a href="/x/diary/films/for/2024/02/01/">1</a></td><td><div data-item-slug="solaris" '
    'data-item-full-display-name="Solaris (1972)"></div></td></tr></table>'
)
T0 = 1_766_000_000.0


@pytest.fixture
def clock(monkeypatch):
    state = {"now": T0}
    monkeypatch.setattr(listcache, "_now", lambda: state["now"])
    return state


def json_response(name):
    return FakeResponse(200, json_data=json.loads(load_fixture(name)))


def make_client(tmp_path, extra=None):
    routes = {
        ("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html")),
        ("POST", LOGIN_URL): json_response("login_success.json"),
        ("GET", WL1): FakeResponse(200, load_fixture("watchlist_page1.html")),  # 2, has next
        ("GET", WL2): FakeResponse(200, load_fixture("watchlist_last_page.html")),  # 1
        ("GET", DI1): FakeResponse(200, load_fixture("diary_page1.html")),  # 3, has next
        ("GET", DI2): FakeResponse(200, DIARY_LAST_PAGE),
        ("POST", ADD_URL): FakeResponse(200, json_data={"result": True}),
        ("POST", REMOVE_URL): FakeResponse(200, json_data={"result": True}),
        ("GET", SIDEBAR_URL): FakeResponse(200, load_fixture("sidebar_user_actions.html")),
        ("POST", SAVE_URL): json_response("save_diary_ok.json"),
    }
    routes.update(extra or {})
    session = FakeSession(routes)
    return LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path), session


def slugs(read):
    return [getattr(i, "slug", None) or i.movie.slug for i in read.items]


# --- models ------------------------------------------------------------------------


def test_from_dict_round_trips():
    movie = Movie("ran", "Ran", 1985, ["Akira Kurosawa"], "https://letterboxd.com/film/ran/", "9")
    assert Movie.from_dict(movie.to_dict()) == movie
    entry = DiaryEntry(movie, "2024-05-12", 4.5, True, True)
    assert DiaryEntry.from_dict(entry.to_dict()) == entry
    with_tmdb = Movie("ran", "Ran", tmdb_id=11)
    assert Movie.from_dict(with_tmdb.to_dict(include_tmdb=True)).tmdb_id == 11
    with pytest.raises(KeyError):
        Movie.from_dict({"slug": "x"})


# --- reads -------------------------------------------------------------------------


def test_second_read_is_served_from_cache_without_requests(tmp_path, clock):
    client, session = make_client(tmp_path)
    first = client.watchlist_read(10)
    assert first.source == "live" and first.as_of == listcache.iso(T0)
    calls = len(session.calls)
    clock["now"] += 60
    second = client.watchlist_read(10)
    assert second.source == "cache" and second.as_of == listcache.iso(T0)
    assert slugs(second) == slugs(first) == ["seven-samurai", "ran", "stalker"]
    assert len(session.calls) == calls


def test_expiry_refetches(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.watchlist_read(10)
    clock["now"] += listcache.TTL + 1
    again = client.watchlist_read(10)
    assert again.source == "live" and session.count("GET", WL1) == 2


def test_refresh_bypasses_and_restores_the_cache(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.watchlist_read(10)
    clock["now"] += 30
    assert client.watchlist_read(10, refresh=True).source == "live"
    assert session.count("GET", WL1) == 2
    assert client.watchlist_read(10).as_of == listcache.iso(T0 + 30)


def test_prefix_serves_requests_up_to_one_less_than_stored(tmp_path, clock):
    client, session = make_client(tmp_path)
    assert len(client.watchlist_read(1).items) == 2  # fetched limit + 1 = 2, cut off
    assert client.watchlist_read(1).source == "cache"
    assert client.watchlist_read(2).source == "live"  # needs 3 > what the prefix proves
    assert session.count("GET", WL1) == 2


def test_default_sized_read_serves_a_later_default_read(tmp_path, clock):
    client, session = make_client(tmp_path)
    many = [Movie(f"m{i}", f"M{i}", 2000, [], None, str(i)) for i in range(101)]
    client.watchlist_list = lambda n: many[:n]  # type: ignore[method-assign]
    assert len(client.watchlist_read(100).items) == 101
    again = client.watchlist_read(100)
    assert again.source == "cache" and len(again.items) == 101
    assert session.count("GET", WL1) == 0


def test_since_read_is_a_prefix_not_the_complete_diary(tmp_path, clock):
    client, session = make_client(tmp_path)
    since = client.diary_read("2024-04-30", 10)
    assert slugs(since) == ["seven-samurai", "ran"] and since.source == "live"
    assert client.diary_read("2024-04-30", 10).source == "cache"
    assert client.diary_read("2024-05-01", 10).source == "cache"  # inside the covered window
    assert client.diary_read("2024-05-12", 10).source == "cache"
    full = client.diary_read(None, 10)  # needs more than the since read proved
    assert full.source == "live" and len(full.items) == 4
    assert client.diary_read("2024-04-30", 10).source == "cache"
    assert client.diary_read(None, 10).source == "cache"  # now complete


def test_since_applies_to_a_complete_cached_list(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.diary_read(None, 10)
    narrowed = client.diary_read("2024-04-30", 10)
    assert narrowed.source == "cache" and slugs(narrowed) == ["seven-samurai", "ran"]
    assert slugs(client.diary_read(None, 1)) == ["seven-samurai", "ran"]  # limit + 1


def test_since_read_cut_by_the_limit_does_not_claim_coverage(tmp_path, clock):
    client, _ = make_client(tmp_path)
    client.diary_read("2020-01-01", 1)  # stops at the limit, not at the window
    assert client.diary_read("2020-01-01", 3).source == "live"


def test_corrupt_cache_file_is_a_miss(tmp_path, clock):
    client, session = make_client(tmp_path)
    path = tmp_path / "lists" / "watchlist.json"
    path.parent.mkdir()
    for junk in ("{not json", "[]", '{"version": 1, "items": "x"}', '{"version": 9}'):
        path.write_text(junk)
        assert client.watchlist_read(10).source == "live"
    assert client.watchlist_read(10).source == "cache"  # the live read repaired it


def test_malformed_cached_items_fall_back_to_live(tmp_path, clock):
    client, _ = make_client(tmp_path)
    client.watchlist_read(10)
    path = tmp_path / "lists" / "watchlist.json"
    data = json.loads(path.read_text())
    data["items"] = [{"slug": "x"}]
    path.write_text(json.dumps(data))
    assert client.watchlist_read(10).source == "live"


def test_unwritable_cache_does_not_break_reads(tmp_path, clock):
    (tmp_path / "lists").write_text("a file where the directory should be")
    client, _ = make_client(tmp_path)
    read = client.watchlist_read(10)
    assert read.source == "live" and len(read.items) == 3


def test_no_account_dir_means_no_cache(tmp_path, clock, monkeypatch):
    monkeypatch.setattr("lbx.config.account_dir", lambda _name: tmp_path / "unused")
    session = FakeSession(
        {
            ("POST", LOGIN_URL): json_response("login_success.json"),
            ("GET", WL1): FakeResponse(200, load_fixture("watchlist_last_page.html")),
        }
    )
    client = LetterboxdClient("alice", "pw", session=session)
    client._account_dir = None
    assert client.watchlist_read(5).source == "live"
    assert client.watchlist_read(5).source == "live"


# --- generation --------------------------------------------------------------------


def test_fetch_superseded_by_a_write_is_not_stored(tmp_path, clock):
    client, _ = make_client(tmp_path)
    cache = ListCache(tmp_path, "watchlist")

    def fetch(_n):
        cache.drop()  # a concurrent write lands while the pages are being read
        return [Movie("ran", "Ran", 1985, [], None, "1")]

    client.watchlist_list = fetch  # type: ignore[method-assign]
    assert client.watchlist_read(5).source == "live"
    assert cache.serve(6) is None
    assert cache.store([], complete=True, since=None, generation=cache.generation())


def test_every_write_bumps_the_generation(tmp_path, clock):
    cache = ListCache(tmp_path, "watchlist")
    assert cache.generation() == 0
    cache.prepend({"slug": "a"})
    cache.remove("a")
    cache.drop()
    assert cache.generation() == 3
    assert cache.fetched_at() is None


# --- write-through -----------------------------------------------------------------


def test_watchlist_add_prepends_and_dedupes(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.watchlist_list = lambda n: [Movie("ran", "Ran", 1985, [], None, "1")]  # type: ignore[method-assign]
    client.watchlist_read(10)
    client.watchlist_add("seven-samurai")
    after = client.watchlist_read(10)
    assert after.source == "cache" and slugs(after) == ["seven-samurai", "ran"]
    client.watchlist_add("seven-samurai")  # already cached: moves to the front, no duplicate
    assert slugs(client.watchlist_read(10)) == ["seven-samurai", "ran"]


def test_watchlist_remove_drops_the_movie(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.watchlist_read(10)
    client.watchlist_remove("seven-samurai")
    after = client.watchlist_read(10)
    assert after.source == "cache" and slugs(after) == ["ran", "stalker"]
    assert session.count("GET", WL1) == 1


def test_diary_add_clears_both_caches(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.watchlist_read(10)
    client.diary_read(None, 10)
    client.diary_add("seven-samurai")
    assert client.watchlist_read(10).source == "live"
    assert client.diary_read(None, 10).source == "live"


def test_unknown_outcome_diary_add_clears_only_the_diary_cache(tmp_path, clock):
    from curl_cffi.requests.exceptions import Timeout

    def timeout(_session):
        raise Timeout("timed out")

    client, _ = make_client(tmp_path, {("POST", SAVE_URL): timeout})
    client.watchlist_read(10)
    client.diary_read(None, 10)
    with pytest.raises(LbxError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.details["outcome"] == "unknown"
    assert client.diary_read(None, 10).source == "live"
    assert client.watchlist_read(10).source == "cache"


def test_failing_cache_write_does_not_fail_a_saved_write(tmp_path, clock, monkeypatch):
    client, session = make_client(tmp_path)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ListCache, "prepend", boom)
    monkeypatch.setattr(ListCache, "drop", boom)
    assert client.watchlist_add("seven-samurai").slug == "seven-samurai"
    assert client.diary_add("seven-samurai").movie.slug == "seven-samurai"
    assert session.count("POST", SAVE_URL) == 1


def test_lock_failure_is_also_swallowed(tmp_path, clock, monkeypatch):
    client, _ = make_client(tmp_path)

    def boom(*_args, **_kwargs):
        raise LbxError("Timed out waiting for a lock file")

    monkeypatch.setattr(ListCache, "remove", boom)
    assert client.watchlist_remove("seven-samurai").slug == "seven-samurai"


# --- CLI output --------------------------------------------------------------------


def test_cli_lists_report_source_and_as_of_and_accept_refresh(tmp_path, clock, monkeypatch, capsys):
    client, session = make_client(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["watchlist", "list"])
    live = json.loads(capsys.readouterr().out)
    assert live["source"] == "live" and live["as_of"] == listcache.iso(T0)
    main(["watchlist", "list"])
    cached = json.loads(capsys.readouterr().out)
    assert cached["source"] == "cache" and cached["as_of"] == live["as_of"]
    assert cached["movies"] == live["movies"] and cached["truncated"] is False
    main(["watchlist", "list", "--refresh"])
    assert json.loads(capsys.readouterr().out)["source"] == "live"

    main(["diary", "list", "--limit", "2"])
    first = json.loads(capsys.readouterr().out)
    assert first["source"] == "live" and first["truncated"] is True
    main(["diary", "list", "--limit", "2"])
    second = json.loads(capsys.readouterr().out)
    assert second["source"] == "cache" and second["entries"] == first["entries"]
    main(["diary", "list", "--refresh", "--limit", "2"])
    assert json.loads(capsys.readouterr().out)["source"] == "live"
