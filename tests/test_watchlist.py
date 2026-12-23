import io
import json
import time
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbx import cli, export, listcache, moviecache
from lbx.cli import main
from lbx.export import mark_stale
from lbx.exportread import watchlist_offline
from lbx.letterboxd import LetterboxdClient, parse_watchlist_page
from lbx.letterboxd.pacing import Budget
from lbx.listcache import ListCache
from lbx.models import Movie
from lbx.moviecache import MovieCache
from lbx.output import AuthError, NotFoundError, RejectedError, UpstreamChangedError

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"
ADD_URL = MOVIE_URL + "add-to-watchlist/"
REMOVE_URL = MOVIE_URL + "remove-from-watchlist/"
LOGIN_URL = "https://letterboxd.com/user/login.do"
PAGE1 = "https://letterboxd.com/alice/watchlist/page/1/"
PAGE2 = "https://letterboxd.com/alice/watchlist/page/2/"


def json_response(name):
    return FakeResponse(200, json_data=json.loads(load_fixture(name)))


def login_ok():
    return json_response("login_success.json")


def make_client(tmp_path, routes):
    session = FakeSession(routes)
    client = LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path)
    return client, session


def base_routes(extra=None):
    routes = {
        ("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html")),
        ("POST", LOGIN_URL): login_ok(),
    }
    routes.update(extra or {})
    return routes


def make_export(tmp_path):
    directory = tmp_path / "export"
    directory.mkdir()
    (directory / "meta.json").write_text(json.dumps({"downloaded_at": "2026-01-01T00:00:00Z"}))
    return directory / "meta.json"


# --- parsing ---------------------------------------------------------------------


def test_parse_watchlist_page_with_next():
    movies, has_next = parse_watchlist_page(load_fixture("watchlist_page1.html"))
    assert has_next is True
    assert [m.slug for m in movies] == ["seven-samurai", "ran"]
    first = movies[0]
    assert (first.title, first.year) == ("Seven Samurai", 1954)
    assert first.letterboxd_id == "51716" and first.short_id == "2axi"
    assert first.url == "https://letterboxd.com/film/seven-samurai/"


def test_parse_watchlist_last_page():
    movies, has_next = parse_watchlist_page(load_fixture("watchlist_last_page.html"))
    assert has_next is False
    assert [m.slug for m in movies] == ["stalker"]


def test_parse_watchlist_real_public_page():
    """Sanitized capture of a current public watchlist page (div.poster-grid > ul.grid)."""
    movies, has_next = parse_watchlist_page(load_fixture("watchlist_public_page1.html"))
    assert has_next is True
    assert [m.slug for m in movies] == [
        "nuisance-bear-2026",
        "your-mother-your-mother-your-mother",
        "la-gradiva",
        "everytime",
        "the-sword-of-doom",
    ]
    last = movies[-1]
    assert (last.title, last.year, last.short_id, last.letterboxd_id) == (
        "The Sword of Doom",
        1966,
        "1EoS",
        "39363",
    )


def test_parse_watchlist_ignores_posters_outside_the_grid(fixture_text):
    # a movie page carries posters but no watchlist grid: nothing is taken from it
    with pytest.raises(UpstreamChangedError):
        parse_watchlist_page(fixture_text("movie_seven_samurai.html"))


def test_parse_watchlist_empty_list_is_not_an_error():
    movies, has_next = parse_watchlist_page('<div class="poster-grid"></div>')
    assert movies == [] and has_next is False


def test_parse_watchlist_markup_changed():
    with pytest.raises(UpstreamChangedError) as exc:
        parse_watchlist_page("<html><body><p>hi</p></body></html>")
    assert exc.value.exit_code == 5


# --- list ------------------------------------------------------------------------


def test_list_stale_session_relogs_in_once_and_retries(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    redirect = FakeResponse(302, headers={"Location": "/user/login/?redirect=%2Falice%2Fwatchlist"})
    client, session = make_client(
        tmp_path,
        base_routes(
            {
                ("GET", PAGE1): [
                    redirect,
                    FakeResponse(200, load_fixture("watchlist_last_page.html")),
                ]
            }
        ),
    )
    assert [m.slug for m in client.watchlist_list()] == ["stalker"]
    assert session.count("POST", LOGIN_URL) == 1
    assert session.count("GET", PAGE1) == 2


def test_list_logged_out_after_relogin_is_auth_error(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    redirect = FakeResponse(302, headers={"Location": "/user/login/"})
    client, session = make_client(tmp_path, base_routes({("GET", PAGE1): redirect}))
    with pytest.raises(AuthError):
        client.watchlist_list()
    assert session.count("POST", LOGIN_URL) == 1


def test_watchlist_list_paginates_until_last_page(tmp_path):
    client, session = make_client(
        tmp_path,
        base_routes(
            {
                ("GET", PAGE1): FakeResponse(200, load_fixture("watchlist_page1.html")),
                ("GET", PAGE2): FakeResponse(200, load_fixture("watchlist_last_page.html")),
            }
        ),
    )
    movies = client.watchlist_list()
    assert [m.slug for m in movies] == ["seven-samurai", "ran", "stalker"]
    assert session.count("GET", PAGE2) == 1


def test_watchlist_list_stops_at_limit(tmp_path):
    client, session = make_client(
        tmp_path,
        base_routes({("GET", PAGE1): FakeResponse(200, load_fixture("watchlist_page1.html"))}),
    )
    movies = client.watchlist_list(limit=1)
    assert [m.slug for m in movies] == ["seven-samurai"]
    assert session.count("GET", PAGE2) == 0


def test_watchlist_list_requires_credentials():
    client = LetterboxdClient(session=FakeSession())
    with pytest.raises(AuthError):
        client.watchlist_list()


# --- add / remove ----------------------------------------------------------------


def test_add_success(tmp_path):
    client, session = make_client(
        tmp_path, base_routes({("POST", ADD_URL): json_response("watchlist_add_ok.json")})
    )
    movie = client.watchlist_add("seven-samurai")
    assert movie.slug == "seven-samurai"
    post = [c for c in session.calls if c[:2] == ("POST", ADD_URL)][0]
    assert post[2]["data"]["__csrf"].startswith("csrf-")


def test_remove_success(tmp_path):
    client, session = make_client(
        tmp_path, base_routes({("POST", REMOVE_URL): json_response("watchlist_add_ok.json")})
    )
    assert client.watchlist_remove(MOVIE_URL).slug == "seven-samurai"
    assert session.count("POST", REMOVE_URL) == 1


def test_rejection_carries_messages(tmp_path):
    rejected = FakeResponse(
        200, json_data={"result": False, "messages": ["Nope."], "errorCodes": ["other"]}
    )
    client, _ = make_client(tmp_path, base_routes({("POST", ADD_URL): rejected}))
    with pytest.raises(RejectedError) as exc:
        client.watchlist_add("seven-samurai")
    assert exc.value.exit_code == 7
    assert exc.value.details["messages"] == ["Nope."]


def test_unknown_slug_does_not_write(tmp_path):
    missing = "https://letterboxd.com/film/nope/"
    client, session = make_client(tmp_path, base_routes({("GET", missing): FakeResponse(404)}))
    with pytest.raises(NotFoundError):
        client.watchlist_add("nope")
    assert not [c for c in session.calls if c[0] == "POST" and "watchlist" in c[1]]


def test_expired_session_triggers_one_relogin(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(
        tmp_path,
        base_routes(
            {
                ("POST", ADD_URL): [
                    json_response("watchlist_not_logged_in.json"),
                    json_response("watchlist_add_ok.json"),
                ]
            }
        ),
    )
    assert client.watchlist_add("seven-samurai").slug == "seven-samurai"
    assert session.count("POST", LOGIN_URL) == 1
    assert session.count("POST", ADD_URL) == 2


def test_still_logged_out_after_relogin_is_auth_error(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(
        tmp_path,
        base_routes({("POST", ADD_URL): json_response("watchlist_not_logged_in.json")}),
    )
    with pytest.raises(AuthError):
        client.watchlist_add("seven-samurai")
    assert session.count("POST", ADD_URL) == 2


# --- export staleness ------------------------------------------------------------


def test_mark_stale_without_export_is_noop(tmp_path):
    mark_stale(tmp_path)
    assert not (tmp_path / "export").exists()


def test_write_marks_export_stale(tmp_path):
    meta = make_export(tmp_path)
    client, _ = make_client(
        tmp_path, base_routes({("POST", ADD_URL): json_response("watchlist_add_ok.json")})
    )
    client.watchlist_add("seven-samurai")
    data = json.loads(meta.read_text())
    assert data["stale"] is True and data["downloaded_at"] == "2026-01-01T00:00:00Z"


def test_failed_write_leaves_export_fresh(tmp_path):
    meta = make_export(tmp_path)
    rejected = FakeResponse(200, json_data={"result": False, "messages": [], "errorCodes": []})
    client, _ = make_client(tmp_path, base_routes({("POST", REMOVE_URL): rejected}))
    with pytest.raises(RejectedError):
        client.watchlist_remove("seven-samurai")
    assert "stale" not in json.loads(meta.read_text())


# --- CLI -------------------------------------------------------------------------


def _patch(monkeypatch, client):
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)


def test_cli_list(monkeypatch, tmp_path, capsys):
    client, _ = make_client(
        tmp_path,
        base_routes({("GET", PAGE1): FakeResponse(200, load_fixture("watchlist_last_page.html"))}),
    )
    _patch(monkeypatch, client)
    main(["watchlist", "list", "--page-size", "5"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["movies"][0]["slug"] == "stalker"


def test_cli_add_and_remove(monkeypatch, tmp_path, capsys):
    client, _ = make_client(
        tmp_path,
        base_routes(
            {
                ("POST", ADD_URL): json_response("watchlist_add_ok.json"),
                ("POST", REMOVE_URL): json_response("watchlist_add_ok.json"),
            }
        ),
    )
    _patch(monkeypatch, client)
    main(["watchlist", "add", "seven-samurai"])
    added = json.loads(capsys.readouterr().out)
    assert added["status"] == "ok" and added["movie"]["slug"] == "seven-samurai"
    main(["watchlist", "remove", "seven-samurai"])
    removed = json.loads(capsys.readouterr().out)
    assert removed["status"] == "ok" and removed["movie"]["slug"] == "seven-samurai"


def test_cli_rejection_exit_7(monkeypatch, tmp_path, capsys):
    rejected = FakeResponse(
        200, json_data={"result": False, "messages": ["Full."], "errorCodes": []}
    )
    client, _ = make_client(tmp_path, base_routes({("POST", ADD_URL): rejected}))
    _patch(monkeypatch, client)
    with pytest.raises(SystemExit) as exc:
        main(["watchlist", "add", "seven-samurai"])
    assert exc.value.code == 7
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["details"]["messages"] == ["Full."]


# --- export-backed reads -----------------------------------------------------------

DIARY_PAGE = "https://letterboxd.com/alice/diary/films/page/1/"
EXPORT_ROWS = (
    "2024-01-05,Ran,1985,https://boxd.it/2b0k\n"
    "2024-05-01,Yojimbo,1961,https://boxd.it/2bfy\n"
    "2023-03-02,Stalker,1979,https://boxd.it/2bdk\n"
)
KNOWN = {"2b0k": "ran", "2bfy": "yojimbo", "2bdk": "stalker"}


@pytest.fixture
def clock(monkeypatch):
    state = {"now": time.time()}
    monkeypatch.setattr(listcache, "now", lambda: state["now"])
    return state


def export_zip(rows=EXPORT_ROWS, name="watchlist.csv"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "Date,Name,Year,Letterboxd URI\n" + rows)
    return buffer.getvalue()


def install(tmp_path, *, age=timedelta(minutes=5), **kw):
    when = datetime.now(UTC) - age
    export.install_export(tmp_path, export_zip(**kw), now=when)
    return when


def know(tmp_path, ids=KNOWN, *, shared=True):
    """Teach the movie cache (shared movies table or the account's short ids) the mappings."""
    cache = MovieCache(None, moviecache.movies_db_path(), account_dir=tmp_path)
    for short_id, slug in ids.items():
        if shared:
            cache._store(Movie(slug=slug, title=slug, short_id=short_id))
        else:
            cache._db.execute("INSERT INTO acct.short_ids VALUES (?, ?)", (short_id, slug))
    cache._db.commit()
    cache.close()


def export_read(client, **kw):
    """`watchlist_read(10)` the way the CLI wires it, with the export as offline source."""
    return client.watchlist_read(10, offline=watchlist_offline(client), **kw)


def live_routes():
    return base_routes(
        {("GET", PAGE1): FakeResponse(200, load_fixture("watchlist_last_page.html"))}
    )


def test_fresh_fully_resolved_export_serves_with_zero_requests(tmp_path, clock):
    when = install(tmp_path)
    know(tmp_path)
    client, session = make_client(tmp_path, live_routes())
    read = export_read(client)
    assert session.calls == []
    assert read.source == "export"
    assert read.as_of == listcache.iso(when.timestamp())
    assert [m.slug for m in read.items] == ["yojimbo", "ran", "stalker"]  # newest added first
    assert read.items[0].title == "Yojimbo" and read.items[0].year == 1961
    assert read.items[0].url == "https://letterboxd.com/film/yojimbo/"


def test_mapping_known_only_in_account_short_ids_counts_as_resolved(tmp_path, clock):
    install(tmp_path)
    know(tmp_path, shared=False)
    client, session = make_client(tmp_path, live_routes())
    assert export_read(client).source == "export"
    assert session.calls == []


def test_one_unresolved_short_link_falls_back_to_live(tmp_path, clock):
    install(tmp_path)
    know(tmp_path, {"2b0k": "ran", "2bfy": "yojimbo"})
    client, session = make_client(tmp_path, live_routes())
    read = export_read(client)
    assert read.source == "live" and session.count("GET", PAGE1) == 1


@pytest.mark.parametrize("case", ["stale", "old", "no_csv", "no_export"])
def test_unusable_export_falls_back_to_live(tmp_path, clock, case):
    if case == "old":
        install(tmp_path, age=timedelta(hours=30))
    elif case == "no_csv":
        install(tmp_path, name="watched.csv")
    elif case == "stale":
        install(tmp_path)
        export.mark_stale(tmp_path)
    know(tmp_path)
    client, session = make_client(tmp_path, live_routes())
    assert export_read(client).source == "live"
    assert session.count("GET", PAGE1) == 1


def test_export_older_than_a_recent_refresh_is_not_used(tmp_path, clock):
    install(tmp_path, age=timedelta(minutes=30))
    know(tmp_path)
    client, session = make_client(tmp_path, live_routes())
    assert export_read(client, refresh=True).source == "live"
    assert session.count("GET", PAGE1) == 1
    clock["now"] += 20 * 60  # the cached read has expired, the export is still older
    read = export_read(client)
    assert read.source == "live" and session.count("GET", PAGE1) == 2


def test_refresh_never_uses_the_export(tmp_path, clock):
    install(tmp_path)
    know(tmp_path)
    client, session = make_client(tmp_path, live_routes())
    assert export_read(client, refresh=True).source == "live"


def test_export_result_is_not_stored_in_the_list_cache(tmp_path, clock):
    when = install(tmp_path)
    know(tmp_path)
    client, session = make_client(tmp_path, live_routes())
    first = client.watchlist_read(2, offline=watchlist_offline(client))
    assert first.source == "export" and len(first.items) == 3  # limit + 1: cut is visible
    clock["now"] = when.timestamp() + 60
    second = client.watchlist_read(
        10, offline=watchlist_offline(client)
    )  # served from the export again, never from the cache
    assert second.source == "export" and second.as_of == first.as_of
    assert [m.slug for m in second.items] == ["yojimbo", "ran", "stalker"]
    assert session.calls == []
    assert not (tmp_path / "lists" / "watchlist.json").exists()  # thinner than a live read


def test_expired_export_cache_is_served_from_the_export_again(tmp_path, clock):
    install(tmp_path)
    know(tmp_path)
    client, session = make_client(tmp_path, live_routes())
    first = export_read(client)
    clock["now"] += 3600
    again = export_read(client)
    assert again.source == "export" and again.as_of == first.as_of
    assert session.calls == []


def test_unwritable_list_cache_still_serves_the_export(tmp_path, clock, monkeypatch):
    install(tmp_path)
    know(tmp_path)

    def broken(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(ListCache, "store", broken)
    client, session = make_client(tmp_path, live_routes())
    assert export_read(client).source == "export"


def test_unreadable_movie_database_falls_back_to_live(tmp_path, clock, monkeypatch):
    install(tmp_path)

    def broken():
        raise OSError("no cache")

    monkeypatch.setattr(moviecache, "movies_db_path", broken)
    client, session = make_client(tmp_path, live_routes())
    assert export_read(client).source == "live"


def test_anonymous_client_has_no_export_path(tmp_path, clock):
    client = LetterboxdClient(session=FakeSession(), account_dir=None)
    assert watchlist_offline(client)(None) is None


def test_diary_never_uses_the_export(tmp_path, clock):
    install(tmp_path)
    know(tmp_path)
    routes = base_routes({("GET", DIARY_PAGE): FakeResponse(200, load_fixture("diary_page1.html"))})
    client, session = make_client(tmp_path, routes)
    read = client.diary_read(None, 2)
    assert read.source == "live" and session.count("GET", DIARY_PAGE) == 1


def test_same_day_export_rows_come_newest_first_like_the_live_list(tmp_path, clock):
    rows = (
        "2023-03-02,Stalker,1979,https://boxd.it/2bdk\n"  # a day's rows are listed oldest first
        "2023-03-02,Ran,1985,https://boxd.it/2b0k\n"
    )
    install(tmp_path, rows=rows)
    know(tmp_path)
    client, _ = make_client(tmp_path, live_routes())
    assert [m.slug for m in export_read(client).items] == [
        "ran",
        "stalker",
    ]


def test_a_failed_watchlist_write_may_have_applied_so_cache_and_export_go_stale(tmp_path, clock):
    from curl_cffi.requests.exceptions import Timeout

    def boom(_session):
        raise Timeout("slow")

    routes = base_routes({("POST", ADD_URL): boom})
    routes[("GET", PAGE1)] = FakeResponse(200, load_fixture("watchlist_last_page.html"))
    client, session = make_client(tmp_path, routes)
    export_read(client)  # fills the list cache
    assert (tmp_path / "lists" / "watchlist.json").exists()
    with pytest.raises(Timeout):
        client.watchlist_add("seven-samurai")
    client.budget = Budget(3600)  # the two timeouts started a long shared cooldown
    assert export_read(client).source == "live"  # the cached list was dropped


def test_a_write_overlapping_another_write_drops_the_cached_list(tmp_path, clock):
    routes = base_routes({("POST", ADD_URL): json_response("watchlist_add_ok.json")})
    routes[("GET", PAGE1)] = FakeResponse(200, load_fixture("watchlist_last_page.html"))
    client, session = make_client(tmp_path, routes)
    client.watchlist_read(10)  # fills the list cache
    cache = ListCache(tmp_path, "watchlist")
    original = client.post_json

    def overlapping(*args, **kwargs):
        result = original(*args, **kwargs)
        cache.prepend({"slug": "other"})  # another process wrote while this POST ran
        return result

    client.post_json = overlapping
    client.watchlist_add("seven-samurai")
    assert cache.serve(1) is None  # response order is not write order: forget the list


def test_an_export_served_read_drops_the_older_cached_list(tmp_path, clock):
    when = install(tmp_path, age=timedelta(minutes=5))
    know(tmp_path)
    client, _ = make_client(tmp_path, live_routes())
    cache = ListCache(tmp_path, "watchlist")
    generation = cache.snapshot()[0]
    cache.store(
        [{"slug": "old"}],
        complete=True,
        since=None,
        generation=generation,
        fetched_at=when.timestamp() - 60,
    )
    clock["now"] = when.timestamp() + 1
    assert export_read(client).source == "export"
    assert cache.serve(1) is None


def test_a_retried_write_that_fails_may_have_applied_so_caches_go_stale(tmp_path, clock):
    from curl_cffi.requests.exceptions import Timeout

    server_error = FakeResponse(500, text="oops")

    def boom(_session):
        raise Timeout("slow")

    routes = base_routes({("POST", ADD_URL): [boom, server_error]})
    routes[("GET", PAGE1)] = FakeResponse(200, load_fixture("watchlist_last_page.html"))
    client, _ = make_client(tmp_path, routes)
    client.budget = Budget(3600)
    client.watchlist_read(10)
    with pytest.raises(Exception, match="HTTP 500"):
        client.watchlist_add("seven-samurai")
    assert ListCache(tmp_path, "watchlist").serve(1) is None
