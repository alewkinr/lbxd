import json

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbxd import cli
from lbxd.cli import main
from lbxd.letterboxd import LetterboxdClient, parse_search_results
from lbxd.output import BlockedError, NotFoundError, UpstreamChangedError

SEARCH_URL = "https://letterboxd.com/s/search/seven%20samurai/?adult"


def make_client(routes):
    return LetterboxdClient(session=FakeSession(routes))


def test_parse_multiple_results_with_directors():
    movies = parse_search_results(load_fixture("search_seven_samurai.html"))
    assert len(movies) == 7
    first = movies[0]
    assert first.slug == "seven-samurai"
    assert first.title == "Seven Samurai"
    assert first.year == 1954
    assert first.directors == ["Akira Kurosawa"]
    assert first.letterboxd_id == "51716"
    assert first.short_id == "2axi"
    assert first.url == "https://letterboxd.com/film/seven-samurai/"
    # tag/list results are not movies
    assert all(m.slug for m in movies)
    multi = next(m for m in movies if m.slug == "the-seventh-samurai")
    assert multi.directors == ["Otis Cary", "Judah Goldman"]


def test_parse_empty_results():
    assert parse_search_results(load_fixture("search_empty.html")) == []


def test_parse_markup_missing():
    with pytest.raises(UpstreamChangedError) as exc:
        parse_search_results("<html><body><p>hi</p></body></html>")
    assert exc.value.exit_code == 5


def test_parse_result_without_slug():
    page = load_fixture("search_seven_samurai.html").replace("data-item-slug", "data-x")
    with pytest.raises(UpstreamChangedError):
        parse_search_results(page)


def test_search_uses_chrome_impersonation_and_encodes_query():
    client = make_client(
        {("GET", SEARCH_URL): FakeResponse(200, load_fixture("search_seven_samurai.html"))}
    )
    movies = client.search("seven samurai")[:2]
    assert [m.slug for m in movies] == ["seven-samurai", "seven-samurai-origins-and-influences"]
    _, url, kwargs = client.session.calls[0]
    assert url == SEARCH_URL
    assert kwargs["impersonate"] == "chrome"


def test_search_no_results_is_not_found():
    client = make_client(
        {("GET", SEARCH_URL): FakeResponse(200, load_fixture("search_empty.html"))}
    )
    with pytest.raises(NotFoundError) as exc:
        client.search("seven samurai")
    assert exc.value.exit_code == 4


def test_search_blocked():
    client = make_client({("GET", SEARCH_URL): FakeResponse(403)})
    with pytest.raises(BlockedError):
        client.search("seven samurai")


def test_cli_search_json(monkeypatch, capsys):
    client = make_client(
        {("GET", SEARCH_URL): FakeResponse(200, load_fixture("search_seven_samurai.html"))}
    )
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["search", "seven samurai", "--page-size", "3"])
    body = json.loads(capsys.readouterr().out)
    assert body["status"] == "ok"
    assert set(body) == {"status", "movies", "next_page_token"}
    assert len(body["movies"]) == 3
    assert body["movies"][0]["slug"] == "seven-samurai"
    assert "tmdb_id" not in body["movies"][0]


def test_cli_search_empty_exit_4(monkeypatch, capsys):
    client = make_client(
        {("GET", SEARCH_URL): FakeResponse(200, load_fixture("search_empty.html"))}
    )
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    with pytest.raises(SystemExit) as exc:
        main(["search", "seven samurai"])
    assert exc.value.code == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["error"]["code"] == "not_found"
