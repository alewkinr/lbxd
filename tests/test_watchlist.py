import json

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbx import cli
from lbx.cli import main
from lbx.export import mark_stale
from lbx.letterboxd import LetterboxdClient, parse_watchlist_page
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
    main(["watchlist", "list", "--limit", "5"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["movies"][0]["slug"] == "stalker"


def test_cli_add_and_remove_status(monkeypatch, tmp_path, capsys):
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
    assert added["status"] == "added" and added["movie"]["slug"] == "seven-samurai"
    main(["watchlist", "remove", "seven-samurai"])
    assert json.loads(capsys.readouterr().out)["status"] == "removed"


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
