"""Page tokens (AIP-158): walking a list, changes between calls, refused tokens."""

import base64
import json

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbx import cli
from lbx.cli import main
from lbx.letterboxd import LetterboxdClient
from lbx.models import DiaryEntry, Movie
from lbx.output import UsageError
from lbx.paging import PageRequest

SEARCH_URL = "https://letterboxd.com/s/search/seven%20samurai/?adult"


def fetch(items, size, token="", query="q"):
    """What a list command does: read `end + 1` items from the top and cut the page."""
    page = PageRequest.parse(size, token, query)
    return page.cut(items[: page.end + 1], lambda x: x)


def walk(items, size):
    pages, token = [], ""
    while True:
        page, token = fetch(items, size, token)
        pages.append(page)
        if not token:
            return pages


@pytest.mark.parametrize("size", [1, 2, 3, 4, 6, 7, 100])
def test_pages_cover_the_list_once(size):
    pages = walk(list("abcdef"), size)
    assert [x for p in pages for x in p] == list("abcdef")
    assert all(len(p) == size for p in pages[:-1]) and pages[-1]  # no empty last page


def test_an_empty_list_has_one_empty_page():
    assert walk([], 5) == [[]]


def test_equal_items_are_told_apart():
    assert walk(list("aaab"), 1) == [["a"], ["a"], ["a"], ["b"]]


def test_the_page_size_can_change_between_pages():
    _, token = fetch(list("abcdef"), 2)
    assert fetch(list("abcdef"), 3, token)[0] == ["c", "d", "e"]


def test_items_added_above_shorten_the_page_but_repeat_and_lose_nothing():
    _, token = fetch(list("abcdef"), 2)
    page, token = fetch(list("Xabcdef"), 2, token)
    assert page == ["c", "d"]
    page, token = fetch(list("YZXabcdef"), 2, token)
    assert page == ["e"] and token  # two more moved it down: short, yet not the end
    assert fetch(list("YZXabcdef"), 2, token) == (["f"], "")


def test_an_item_removed_above_hides_nothing():
    _, token = fetch(list("abcdef"), 2)
    assert fetch(list("bcdef"), 2, token)[0] == ["c", "d"]


def test_a_removed_last_item_refuses_the_token():
    _, token = fetch(list("abcdef"), 2)
    with pytest.raises(UsageError) as exc:
        fetch(list("acdef"), 2, token)
    assert exc.value.details == {"variable": "--page-token"}


def test_a_token_of_another_query_is_refused():
    _, token = fetch(list("abc"), 1, query="one")
    with pytest.raises(UsageError):
        fetch(list("abc"), 1, token, query="two")


@pytest.mark.parametrize(
    "token",
    ["x", "é", "!!!!", "a" * 5, "AAAA", base64.urlsafe_b64encode(b"0.aaaaaa.bbbbbbbbbb").decode()],
)
def test_malformed_tokens_are_refused(token):
    with pytest.raises(UsageError):
        PageRequest.parse(1, token, "q")


# --- commands ----------------------------------------------------------------------


def walk_cli(args, field, capsys):
    pages, token = [], ""
    while True:
        main([*args, "--page-token", token])
        out = json.loads(capsys.readouterr().out)
        pages.append(out[field])
        token = out["next_page_token"]
        if not token:
            return pages


class FakeClient:
    """Serves `limit + 1` items like LetterboxdClient, without an account directory."""

    account_path = None

    def __init__(self, watchlist=(), diary=()):
        self.watchlist, self.diary = list(watchlist), list(diary)

    def watchlist_read(self, limit, refresh=False, offline=None):
        return _Read(self.watchlist[: limit + 1])

    def diary_read(self, since, limit, refresh=False):
        return _Read([e for e in self.diary if not since or e.watched_on >= since][: limit + 1])


class _Read:
    def __init__(self, items):
        self.items = items


def test_cli_watchlist(monkeypatch, capsys):
    client = FakeClient(watchlist=[Movie(slug=s, title=s) for s in "abcde"])
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    pages = walk_cli(["watchlist", "list", "--page-size", "2"], "movies", capsys)
    assert [[m["slug"] for m in p] for p in pages] == [["a", "b"], ["c", "d"], ["e"]]


def test_cli_diary_with_since_and_a_movie_logged_twice(monkeypatch, capsys):
    days = ["2024-05-03", "2024-05-02", "2024-05-02", "2024-04-01"]
    rows = [DiaryEntry(Movie(slug="ran", title="Ran"), day) for day in days]
    monkeypatch.setattr(cli, "make_client", lambda **_kw: FakeClient(diary=rows))
    args = ["diary", "list", "--since", "2024-05-01", "--page-size", "1"]
    pages = walk_cli(args, "entries", capsys)
    assert [[e["watched_on"] for e in p] for p in pages] == [[d] for d in days[:3]]

    main(args)
    token = json.loads(capsys.readouterr().out)["next_page_token"]
    with pytest.raises(SystemExit) as exc:  # the token belongs to the --since read
        main(["diary", "list", "--page-token", token])
    assert exc.value.code == 2
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "usage" and error["details"] == {"variable": "--page-token"}


def test_cli_search(monkeypatch, capsys):
    session = FakeSession(
        {("GET", SEARCH_URL): FakeResponse(200, load_fixture("search_seven_samurai.html"))}
    )
    client = LetterboxdClient(session=session)
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["search", "seven samurai", "--page-size", "100"])
    whole = json.loads(capsys.readouterr().out)
    assert whole["next_page_token"] == "" and len(whole["movies"]) > 2
    pages = walk_cli(["search", "seven samurai", "--page-size", "2"], "movies", capsys)
    assert [m for p in pages for m in p] == whole["movies"]


@pytest.mark.parametrize(
    "args", [["search", "x"], ["watchlist", "list"], ["diary", "list"], ["recommend-candidates"]]
)
def test_cli_refuses_a_bad_token_before_any_request(args, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda **_kw: pytest.fail("client built"))
    monkeypatch.setattr(cli, "make_tmdb", lambda: pytest.fail("TMDB client built"))
    with pytest.raises(SystemExit) as exc:
        main([*args, "--page-token", "nope"])
    assert exc.value.code == 2
