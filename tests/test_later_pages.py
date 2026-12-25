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


def watchlist(count, tmp_path, per_page=28):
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
        [1, 2, 3, 4],
        [4, 5, 6, 7, 8],
        [8, 9, 10, 11],
        [11, 12, 13, 14, 15],
        [15, 16, 17, 18],
    ]


@pytest.mark.parametrize("count", [1, 28, 29, 56, 57, 100])
@pytest.mark.parametrize("size", [1, 27, 28, 29, 56])
@pytest.mark.parametrize("per_page", [28, 20, 40])  # 20 and 40: the site changed its page size
def test_every_walk_covers_the_list_once(count, size, per_page, tmp_path):
    site, _, read = watchlist(count, tmp_path, per_page)
    pages = walk(read, size)
    assert [m for p in pages for m in p] == site.items
    assert all(len(p) == size for p in pages[:-1])


def test_another_site_page_size_is_noticed(tmp_path):
    site, _, read = watchlist(500, tmp_path, per_page=20)
    _, token = read(300)
    read(20, token)
    assert site.read == [11, 15, 16, 17]  # 11 by the usual size, then the right place


@pytest.mark.parametrize(
    ("size", "change", "asked"),
    [  # the token's item is the last or first one of site page 4
        (112, lambda items: ["new", *items], [4, 5, 6]),  # moved to the next site page
        (85, lambda items: items[1:], [4, 5, 3]),  # moved to the previous one
    ],
)
def test_items_added_or_removed_above_neither_repeat_nor_hide(size, change, asked, tmp_path):
    site, _, read = watchlist(300, tmp_path)
    before = list(site.items)
    _, token = read(size)
    site.items = change(site.items)
    found, _ = read(28, token)
    assert found == before[size : size + 28]
    assert site.read == asked


def test_a_big_shift_falls_back_to_the_top(tmp_path):
    site, _, read = watchlist(300, tmp_path)
    before = list(site.items)
    _, token = read(100)
    site.items = [f"new{i}" for i in range(90)] + site.items
    found = []
    while token:  # pages can be short, as the items added above move the list down
        movies, token = read(100, token)
        found += movies
    assert found == before[100:]


def test_a_list_that_got_shorter_than_the_token_falls_back(tmp_path):
    site, _, read = watchlist(120, tmp_path)
    _, token = read(115)
    site.items = site.items[60:]  # site page 5 is a 404 now
    assert read(100, token) == (site.items[55:], "")
    assert site.read[0] == 5


def test_a_removed_item_refuses_the_token(tmp_path):
    site, _, read = watchlist(300, tmp_path)
    _, token = read(100)
    site.items.remove("m99")
    with pytest.raises(UsageError):
        read(100, token)


def test_a_later_page_uses_the_cache_and_leaves_it_alone(tmp_path):
    site, client, read = watchlist(300, tmp_path)
    _, token = read(100)
    assert read(50, token)[0] == site.items[100:150]  # the cache holds only 101
    assert site.read == [4, 5, 6]
    assert read(100)[0] == site.items[:100] and site.read == []  # the first page still cached
    client.watchlist_read(300)
    assert read(50, token)[0] == site.items[100:150] and site.read == []
    assert read(50, token, refresh=True)[0] == site.items[100:150] and site.read == [4, 5, 6]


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
    _, token = read(100)
    site.html = lambda _items, _more: "<html><body><p>new design</p></body></html>"
    with pytest.raises(UpstreamChangedError):
        read(100, token)
