"""Later list pages start near the token's item instead of at the top of the list."""

import re
from math import ceil

import pytest
from conftest import FakeResponse, FakeSession

from lbxd.letterboxd import LetterboxdClient
from lbxd.output import UpstreamChangedError, UsageError
from lbxd.paging import PageRequest

PAGE_URL = re.compile(r"https://letterboxd\.com/alice/(watchlist|diary/films)/page/(\d+)/")
NEXT = '<div class="pagination"><a class="next" href="#">Older</a></div>'


def watchlist_html(slugs, more):
    items = "".join(
        f'<li class="griditem"><div data-item-slug="{s}" data-item-full-display-name="{s}">'
        "</div></li>"
        for s in slugs
    )
    return f'<div class="poster-grid"><ul class="grid">{items}</ul></div>{NEXT if more else ""}'


def diary_html(rows, more):
    items = "".join(
        f'<tr class="diary-entry-row" data-viewing-id="{entry_id}"><td class="col-daydate">'
        f'<a href="/x/diary/films/for/{day.replace("-", "/")}/">1</a></td><td>'
        f'<div data-item-slug="ran" data-item-full-display-name="Ran"></div></td></tr>'
        for entry_id, day in rows
    )
    return f'<table class="diary-table">{items}</table>{NEXT if more else ""}'


class Site(FakeSession):
    """Serves `items` in site pages of `per_page`, and notes the page numbers asked for."""

    def __init__(self, items, per_page, html):
        super().__init__()
        self.items, self.per_page, self.html = list(items), per_page, html
        self.read: list[int] = []

    def _handle(self, method, url, **kwargs):
        if method == "POST":
            return FakeResponse(200, json_data={"result": "success"})
        match = PAGE_URL.fullmatch(url)
        if match is None:
            return super()._handle(method, url, **kwargs)
        number = int(match.group(2))
        self.read.append(number)
        if number > max(1, ceil(len(self.items) / self.per_page)):
            return FakeResponse(404, "")
        start = (number - 1) * self.per_page
        more = start + self.per_page < len(self.items)
        return FakeResponse(200, self.html(self.items[start : start + self.per_page], more))


def client_for(site, tmp_path):
    return LetterboxdClient("alice", "pw", session=site, account_dir=tmp_path)


def watchlist(count, tmp_path, per_page=100):
    site = Site([f"m{i}" for i in range(count)], per_page, watchlist_html)
    client = client_for(site, tmp_path)

    def read(size, token="", **kw):
        site.read.clear()
        movies, token = client.watchlist_page(PageRequest.parse(size, token, "w"), **kw)
        return [m.slug for m in movies], token

    return site, client, read


def walk(read, size):
    """The pages of a list, read until the token is empty."""
    pages, token = [], ""
    while True:
        found, token = read(size, token)
        pages.append(found)
        if not token:
            return pages


def test_walking_a_long_watchlist_reads_each_part_about_once(tmp_path):
    site, _, read = watchlist(500, tmp_path)
    found, token, asked = [], "", []
    while True:
        movies, token = read(100, token)
        found += movies
        asked.append(list(site.read))
        if not token:
            break
    assert found == site.items
    assert asked == [
        [1, 2],
        [1, 2, 3],  # still on the first site page: read from the top
        [2, 3, 4],
        [3, 4, 5],
        [4, 5],
    ]


@pytest.mark.parametrize("count", [1, 100, 101, 200, 201, 250])
@pytest.mark.parametrize("size", [1, 99, 100, 101, 200])
@pytest.mark.parametrize("per_page", [100, 28, 150])  # 28 and 150: the site changed its page size
def test_every_walk_covers_the_list_once(count, size, per_page, tmp_path):
    site, _, read = watchlist(count, tmp_path, per_page)
    pages = walk(read, size)
    assert [m for p in pages for m in p] == site.items
    assert all(len(p) == size for p in pages[:-1])


def test_another_site_page_size_is_noticed(tmp_path):
    site, _, read = watchlist(500, tmp_path, per_page=28)
    _, token = read(300)
    read(20, token)
    assert site.read == [3, 11, 12]  # 3 by the usual size, then the right place


@pytest.mark.parametrize(
    ("size", "change", "asked"),
    [  # the token's item is the last or first one of site page 4
        (400, lambda items: ["new", *items], [4, 5]),  # moved to the next site page
        (301, lambda items: items[1:], [4, 5, 3]),  # moved to the previous one
    ],
)
def test_items_added_or_removed_above_neither_repeat_nor_hide(size, change, asked, tmp_path):
    site, _, read = watchlist(600, tmp_path)
    before = list(site.items)
    _, token = read(size)
    site.items = change(site.items)
    found, _ = read(28, token)
    assert found == before[size : size + 28]
    assert site.read == asked


def test_a_big_shift_falls_back_to_the_top(tmp_path):
    site, _, read = watchlist(900, tmp_path)
    before = list(site.items)
    _, token = read(250)
    site.items = [f"new{i}" for i in range(250)] + site.items
    found = []
    while token:  # pages can be short, as the items added above move the list down
        movies, token = read(300, token)
        found += movies
    assert found == before[250:]


def test_a_list_that_got_shorter_than_the_token_falls_back(tmp_path):
    site, _, read = watchlist(450, tmp_path)
    _, token = read(430)
    site.items = site.items[250:]  # site page 5 is a 404 now
    assert read(100, token) == (site.items[180:], "")
    assert site.read[0] == 5


def test_a_removed_item_refuses_the_token(tmp_path):
    site, _, read = watchlist(300, tmp_path)
    _, token = read(150)
    site.items.remove("m149")
    with pytest.raises(UsageError):
        read(100, token)


def test_a_later_page_uses_the_cache_and_leaves_it_alone(tmp_path):
    site, client, read = watchlist(600, tmp_path)
    _, token = read(250)
    assert read(50, token)[0] == site.items[250:300]  # the cache holds only 251
    assert site.read == [3, 4]
    assert read(250)[0] == site.items[:250] and site.read == []  # the first page still cached
    client.watchlist_read(300)
    assert read(50, token)[0] == site.items[250:300] and site.read == []
    assert read(50, token, refresh=True)[0] == site.items[250:300] and site.read == [3, 4]


def test_a_later_diary_page_stops_at_since(tmp_path):
    rows = [(1000 - i, "2024-05-02" if i < 180 else "2024-04-01") for i in range(400)]
    site = Site(rows, 50, diary_html)
    client = client_for(site, tmp_path)

    def read(size, token=""):
        site.read.clear()
        page = PageRequest.parse(size, token, "d")
        entries, token = client.diary_page("2024-05-01", page)
        return [int(e.entry_id) for e in entries], token

    first, token = read(100)
    assert site.read == [1, 2, 3]
    second, token = read(100, token)
    assert site.read == [2, 3, 4] and token == ""
    assert first + second == [entry_id for entry_id, _ in rows[:180]]


def test_markup_change_on_a_later_page_is_reported(tmp_path):
    site, _, read = watchlist(300, tmp_path)
    _, token = read(150)
    site.html = lambda _items, _more: "<html><body><p>new design</p></body></html>"
    with pytest.raises(UpstreamChangedError):
        read(100, token)
