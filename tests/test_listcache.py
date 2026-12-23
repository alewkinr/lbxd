"""The per-account list cache: serving rules, write-through and the CLI output fields."""

import json

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbx import cli, filelock, listcache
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
SAVE_URL = "https://letterboxd.com/api/v0/production-log-entries"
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
    monkeypatch.setattr(listcache, "now", lambda: state["now"])
    return state


def json_response(name):
    return FakeResponse(
        200,
        json_data=json.loads(load_fixture(name)),
        headers={"Content-Type": "application/json;charset=UTF-8"},
    )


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
    assert cache.store([], complete=True, since=None, generation=cache.snapshot()[0])


def test_every_write_bumps_the_generation(tmp_path, clock):
    cache = ListCache(tmp_path, "watchlist")
    assert cache.snapshot() == (0, None)
    cache.prepend({"slug": "a"})
    cache.remove("a")
    cache.drop()
    assert cache.snapshot() == (3, None)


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


def test_unknown_outcome_diary_add_clears_both_list_caches(tmp_path, clock):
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
    assert client.watchlist_read(10).source == "live"  # the entry may have unlisted it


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


def test_cli_lists_use_the_cache_and_accept_refresh(tmp_path, clock, monkeypatch, capsys):
    client, session = make_client(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)

    def output(*args):
        main(list(args))
        return json.loads(capsys.readouterr().out)

    live = output("watchlist", "list")
    assert set(live) == {"status", "movies", "truncated"} and live["truncated"] is False
    assert output("watchlist", "list") == live
    assert session.count("GET", WL1) == 1  # the second read came from the cache
    assert output("watchlist", "list", "--refresh") == live
    assert session.count("GET", WL1) == 2

    first = output("diary", "list", "--limit", "2")
    assert set(first) == {"status", "entries", "truncated"} and first["truncated"] is True
    assert output("diary", "list", "--limit", "2") == first
    assert session.count("GET", DI1) == 1
    assert output("diary", "list", "--refresh", "--limit", "2") == first
    assert session.count("GET", DI1) == 2


def test_a_corrupt_cache_is_repaired_by_the_next_live_read(tmp_path, clock):
    client, session = make_client(tmp_path)
    client.watchlist_read(10)
    path = tmp_path / "lists" / "watchlist.json"
    data = json.loads(path.read_text())
    data["items"] = [{"slug": "x"}]
    path.write_text(json.dumps(data))
    assert client.watchlist_read(10).source == "live"
    assert client.watchlist_read(10).source == "cache"  # the live read overwrote the bad entry


def test_saved_cache_file_is_private_and_leaves_no_temp_file(tmp_path, clock):
    client, _ = make_client(tmp_path)
    client.watchlist_read(10)
    files = list((tmp_path / "lists").iterdir())
    assert not [f for f in files if f.name.endswith(".tmp")]
    assert (tmp_path / "lists" / "watchlist.json").stat().st_mode & 0o777 == 0o600


def test_a_failed_save_removes_its_temp_file(tmp_path, monkeypatch):
    cache = ListCache(tmp_path, listcache.WATCHLIST)
    monkeypatch.setattr(filelock.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        cache.store([], complete=True, since=None, generation=0, fetched_at=T0)
    assert [f for f in (tmp_path / "lists").iterdir() if f.name.endswith(".tmp")] == []


def test_unknown_stored_version_is_a_miss(tmp_path, clock):
    client, _ = make_client(tmp_path)
    client.watchlist_read(10)
    path = tmp_path / "lists" / "watchlist.json"
    data = json.loads(path.read_text())
    data["version"] = 99
    path.write_text(json.dumps(data))
    assert ListCache(tmp_path, listcache.WATCHLIST).serve(1, at=T0) is None


def test_partly_valid_stored_items_are_a_miss(tmp_path):
    cache = ListCache(tmp_path, listcache.WATCHLIST)
    cache.store([{"slug": "a"}], complete=True, since=None, generation=0, fetched_at=T0)
    path = tmp_path / "lists" / "watchlist.json"
    data = json.loads(path.read_text())
    data["items"] = [{"slug": "a"}, "not a dict"]
    path.write_text(json.dumps(data))
    assert cache.serve(1, at=T0) is None


def test_ttl_boundary_and_limit_boundary(tmp_path):
    cache = ListCache(tmp_path, listcache.WATCHLIST)
    items = [{"slug": "a"}, {"slug": "b"}]
    cache.store(items, complete=False, since=None, generation=0, fetched_at=T0)
    assert cache.serve(2, at=T0 + listcache.TTL) is not None  # exactly 15 minutes old
    assert cache.serve(2, at=T0 + listcache.TTL + 1) is None
    assert cache.serve(2, at=T0) is not None  # limit equal to the stored count
    assert cache.serve(3, at=T0) is None  # a longer prefix is needed to show the cut


def test_snapshot_reads_generation_and_fetch_time_together(tmp_path):
    cache = ListCache(tmp_path, listcache.WATCHLIST)
    assert cache.snapshot() == (0, None)
    cache.store([], complete=True, since=None, generation=0, fetched_at=T0)
    cache.prepend({"slug": "a"})
    assert cache.snapshot() == (1, T0)


def test_concurrent_writers_in_real_processes_lose_no_update(tmp_path):
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from lbx.listcache import ListCache

        cache = ListCache(Path(sys.argv[1]), "watchlist")
        for i in range(15):
            cache.prepend({"slug": f"{sys.argv[2]}-{i}"})
        """
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path), name], stderr=subprocess.PIPE
        )
        for name in ("a", "b", "c")
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0, proc.stderr.read()
    stored = json.loads((tmp_path / "lists" / "watchlist.json").read_text())
    assert len(stored["items"]) == 45 and stored["generation"] == 45


def test_an_older_fetch_stored_late_does_not_replace_a_newer_one(tmp_path):
    cache = ListCache(tmp_path, "watchlist")
    generation = cache.snapshot()[0]
    assert cache.store(
        [{"slug": "new"}], complete=True, since=None, generation=generation, fetched_at=T0 + 10
    )
    assert not cache.store(
        [{"slug": "old"}], complete=True, since=None, generation=generation, fetched_at=T0
    )
    assert cache.serve(1, at=T0 + 11) == ([{"slug": "new"}], T0 + 10)


def test_an_oversized_integer_timestamp_is_a_miss(tmp_path):
    cache = ListCache(tmp_path, "watchlist")
    path = tmp_path / "lists" / "watchlist.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 1, "generation": 0, "fetched_at": ' + "9" * 400 + ', "items": []}')
    assert cache.snapshot() == (0, None)
    cache.drop()  # invalidation must not raise either


def test_a_newer_export_wins_over_a_valid_cached_prefix(tmp_path, clock):
    client, _ = make_client(tmp_path)
    assert client.watchlist_read(5).source == "live"  # fills the cache
    movie = Movie("ran", "Ran", 1985, [], None, "1")
    read = client.watchlist_read(5, offline=lambda newest: ([movie], T0 + 5))
    assert read.source == "export"


def test_a_stored_time_in_the_future_is_overwritten_by_a_live_read(tmp_path):
    cache = ListCache(tmp_path, "watchlist")
    generation = cache.snapshot()[0]
    future = listcache.now() + 3600
    assert cache.store(
        [{"slug": "x"}], complete=True, since=None, generation=generation, fetched_at=future
    )
    assert cache.snapshot()[1] is None  # not a usable "newest"
    assert cache.store(
        [{"slug": "y"}],
        complete=True,
        since=None,
        generation=generation,
        fetched_at=listcache.now(),
    )
    assert cache.serve(1) is not None


@pytest.mark.parametrize(
    "patch",
    [
        {"rating": float("inf")},
        {"rating": True},
        {"liked": "false"},
        {"rewatch": 1},
        {"watched_on": 5},
    ],
)
def test_diary_entries_with_wrong_types_do_not_decode(patch):
    entry = DiaryEntry(Movie("ran", "Ran"), "2024-05-12", 4.5, True, False)
    with pytest.raises((TypeError, ValueError)):
        DiaryEntry.from_dict({**entry.to_dict(), **patch})


def test_drop_if_older_keeps_a_newer_stored_read(tmp_path):
    cache = ListCache(tmp_path, "watchlist")
    generation = cache.snapshot()[0]
    cache.store(
        [{"slug": "a"}], complete=True, since=None, generation=generation, fetched_at=T0 + 10
    )
    cache.drop_if_older(T0 + 5)  # the export is older than the stored read
    assert cache.serve(1, at=T0 + 11) is not None
    cache.drop_if_older(T0 + 20)
    assert cache.serve(1, at=T0 + 21) is None


def test_write_through_drops_when_another_write_intervened(tmp_path):
    cache = ListCache(tmp_path, "watchlist")
    generation = cache.snapshot()[0]
    cache.store([{"slug": "a"}], complete=True, since=None, generation=generation, fetched_at=T0)
    cache.write_through(generation, {"slug": "b"}, "b")  # in order: patched
    assert cache.serve(5, at=T0 + 1)[0] == [{"slug": "b"}, {"slug": "a"}]
    cache.write_through(generation, None, "b")  # stale expectation: dropped, not patched
    assert cache.serve(5, at=T0 + 1) is None


def test_future_dated_export_is_never_authoritative(tmp_path, monkeypatch):
    from lbx import exportread

    class Found:
        resolved = True
        rows: list = []
        downloaded_at = __import__("datetime").datetime.fromtimestamp(listcache.now() + 3600)

    client, _ = make_client(tmp_path)
    monkeypatch.setattr(exportread.export, "watchlist_if_fresh", lambda *a: Found())
    assert exportread.watchlist_offline(client)(None) is None


@pytest.mark.parametrize(
    "patch",
    [{"year": float("inf")}, {"directors": "Kurosawa"}, {"title": 5}, {"slug": 3}],
)
def test_movies_with_wrong_types_do_not_decode(patch):
    data = {**Movie("a", "A", 2000, ["d"], "u", "1").to_dict(), **patch}
    with pytest.raises((TypeError, ValueError)):
        Movie.from_dict(data)


def test_an_oversized_integer_rating_does_not_decode():
    entry = DiaryEntry(Movie("a", "A", 2000, [], "u", "1"), "2024-01-01", 4.0).to_dict()
    entry["rating"] = 10**400
    with pytest.raises((TypeError, ValueError)):
        DiaryEntry.from_dict(entry)


def test_cli_watchlist_pages_cover_the_list_once(tmp_path, clock, monkeypatch, capsys):
    client, session = make_client(tmp_path)  # 3 movies on 2 site pages
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)

    def page(number, limit="2"):
        main(["watchlist", "list", "--page", number, "--limit", limit])
        out = json.loads(capsys.readouterr().out)
        return [m["slug"] for m in out["movies"]], out["truncated"]

    first, more = page("1")
    assert len(first) == 2 and more is True
    second, more = page("2")
    assert len(second) == 1 and more is False
    main(["watchlist", "list"])
    whole = [m["slug"] for m in json.loads(capsys.readouterr().out)["movies"]]
    assert first + second == whole
    assert page("3") == ([], False)  # past the end: empty, not an error
    assert page("3", "1") == (whole[2:], False)  # an exactly full last page
    calls = session.count("GET", WL1)
    assert page("1") == (first, True) and session.count("GET", WL1) == calls  # from the cache


def test_cli_diary_page_respects_since(tmp_path, clock, monkeypatch, capsys):
    client, _ = make_client(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    args = ["diary", "list", "--since", "2024-04-30", "--limit", "1", "--page"]
    main([*args, "1"])
    first = json.loads(capsys.readouterr().out)
    main([*args, "2"])
    second = json.loads(capsys.readouterr().out)
    assert [e["movie"]["slug"] for e in first["entries"]] == ["seven-samurai"]
    assert [e["movie"]["slug"] for e in second["entries"]] == ["ran"]
    assert first["truncated"] is True and second["truncated"] is False
