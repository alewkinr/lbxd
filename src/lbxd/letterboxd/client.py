"""Letterboxd client: movie, search, watchlist, diary, export and TMDB lookups.

Scraping is ported from the original letterboxd_stats tool (MIT, (c) 2024 mBaratta96);
see LICENCE.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import date
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from curl_cffi.requests.exceptions import RequestException

from lbxd import export, listcache
from lbxd.export import ExportStatus
from lbxd.letterboxd.parsers import (
    parse_diary_page,
    parse_movie_page,
    parse_search_results,
    parse_sidebar_movie_id,
    parse_sidebar_movie_lid,
    parse_watchlist_page,
    validate_date,
    validate_rating,
)
from lbxd.letterboxd.session import (
    REDIRECTS,
    SEARCH_IMPERSONATE,
    LetterboxdSession,
    challenge_page,
    classify_status,
    content_type,
    export_logged_out,
    page_logged_out,
    redirect_location,
    reject_challenge,
    sidebar_logged_out,
)
from lbxd.letterboxd.urls import BASE_URL, SHORT_HOST, short_url, slug_from_url
from lbxd.listcache import ListCache
from lbxd.models import DiaryEntry, Movie
from lbxd.output import (
    AuthError,
    BlockedError,
    LbxdError,
    NotFoundError,
    RejectedError,
    UnknownOutcomeError,
    UpstreamChangedError,
    UsageError,
)
from lbxd.paging import PageRequest


def _today() -> str:
    return date.today().isoformat()


def _bool_str(value: bool) -> str:
    """Boolean as the "true"/"false" string the form endpoints expect."""
    return "true" if value else "false"


def _redirect_slug(res: Any) -> str | None:
    """Slug a redirect response points at (None for no redirect or a non-movie target)."""
    location = redirect_location(res)
    if res.status_code in REDIRECTS and location:
        return slug_from_url(urljoin(BASE_URL, location))
    return None


# Items on one page of the site's lists when signed in. Only a first guess where an item is: a wrong
# value costs a request or a read from the top, never a wrong result.
WATCHLIST_SITE_PAGE = 100
DIARY_SITE_PAGE = 50

# One page of a site list by number: its items, and whether another page follows.
type SitePages[T] = Callable[[int], tuple[list[T], bool]]

# A cache that cannot be read or written is never fatal: reads go live, writes already happened.
BEST_EFFORT = (OSError, LbxdError)


class LetterboxdClient(LetterboxdSession):
    """Letterboxd scraping and writes on top of the authenticated session."""

    # movie

    def resolve_slug(self, value: str) -> str:
        """Turn a slug, letterboxd.com film URL or boxd.it short link into a slug."""
        slug = slug_from_url(value)
        if slug:
            return slug
        parsed = urlparse(value if "//" in value else "//" + value)
        if (parsed.hostname or "").lower() == SHORT_HOST:
            res = self._send(
                "GET",
                short_url(parsed.path.lstrip("/")),
                kind="read",
                retry=True,
                allow_redirects=False,
            )
            slug = _redirect_slug(res)
            if slug:
                return slug
            classify_status(res, what="short link")
            reject_challenge(res, "short link")  # not "no such link": misses get cached
            raise NotFoundError("Short link does not point to a movie", {"value": value})
        raise UsageError(f"Not a movie slug or Letterboxd URL: {value}", {"value": value})

    def get_movie(self, value: str) -> Movie:
        slug = self.resolve_slug(value)
        res = self.get(f"/film/{slug}/")
        classify_status(res, what=f"movie '{slug}'")
        reject_challenge(res, f"movie '{slug}'")
        return parse_movie_page(res.text)

    def search(self, query: str) -> list[Movie]:
        """The first results page of a search; raises NotFoundError when nothing matches."""
        res = self._send(
            "GET",
            f"{BASE_URL}/s/search/{quote(query.strip(), safe='')}/?adult",
            kind="read",
            retry=True,
            impersonate=SEARCH_IMPERSONATE,
        )
        classify_status(res, what="search")
        movies = parse_search_results(res.text)
        if not movies:
            raise NotFoundError(f"No movies found for '{query}'", {"query": query})
        return movies

    # watchlist

    def _authed_page(self, path: str, what: str, logged_out: Any = page_logged_out) -> Any:
        """GET a signed-in HTML page; one re-login and retry when it shows logged out."""
        res = self.authed_request(lambda _token: self.get(path), logged_out=logged_out)
        classify_status(res, what=what)
        return res

    def _mark_export_stale(self) -> None:
        """Best effort: the write already succeeded, so a cache failure must not
        turn it into an error (a retry would duplicate the write)."""
        if self._account_dir is not None:
            with contextlib.suppress(*BEST_EFFORT):
                export.mark_stale(self._account_dir)

    def _list_cache(self, name: str) -> ListCache | None:
        return ListCache(self._account_dir, name) if self._account_dir is not None else None

    def _cache_update(self, name: str, update: Callable[[ListCache], None]) -> None:
        """Best effort write-through: the write already succeeded, so a cache failure
        must not turn it into an error (a retry could duplicate the write)."""
        cache = self._list_cache(name)
        if cache is None:
            return
        with contextlib.suppress(*BEST_EFFORT):
            update(cache)

    def _saved_list[T](
        self,
        name: str,
        decode: Callable[[dict[str, Any]], T],
        want: int,
        since: str | None,
        refresh: bool,
        offline: Callable[[float | None], tuple[list[T], float] | None] | None = None,
    ) -> tuple[list[T] | None, ListCache | None, int | None]:
        """Up to `want` items from saved data (None when it cannot serve them), and the usable
        cache with its generation for storing a live read."""
        cache = self._list_cache(name)
        generation: int | None = None
        newest: float | None = None
        hit = None
        if cache is not None:
            try:
                hit = None if refresh else cache.serve(want, since)
                generation, newest = cache.snapshot()
            except BEST_EFFORT:
                cache = None  # unusable cache: read live and do not store
        exported = None
        if offline is not None and not refresh:
            # a fresh export newer than the cached read wins over a cached prefix
            exported = offline(newest)
        if exported is not None:
            # not stored in the list cache: export rows are thinner (no directors or
            # ids) than a live read, and a cache hit must not return less than live
            items, as_of = exported
            if cache is not None and newest is not None:
                # the cached list is older than the export: a later write must not
                # patch it and bring back a view without the movies the export showed
                self._cache_update(name, lambda c: c.drop_if_older(as_of))
            return items[:want], cache, generation
        if hit is not None:
            try:
                return [decode(i) for i in hit[0]], cache, generation
            except (KeyError, TypeError, ValueError):
                pass  # undecodable entries: read live, which overwrites them
        return None, cache, generation

    def _read_list[T](
        self,
        name: str,
        decode: Callable[[dict[str, Any]], T],
        encode: Callable[[T], dict[str, Any]],
        fetch: Callable[[int], list[T]],
        limit: int,
        since: str | None,
        refresh: bool,
        offline: Callable[[float | None], tuple[list[T], float] | None] | None = None,
    ) -> list[T]:
        """Up to `limit + 1` items, from the list cache when it can serve them."""
        want = limit + 1
        saved, cache, generation = self._saved_list(name, decode, want, since, refresh, offline)
        if saved is not None:
            return saved
        fetched_at = listcache.now()  # before the fetch: a slow read must not look newer
        items = fetch(want)
        if cache is not None and generation is not None:
            natural = len(items) < want  # the list (or the --since window) ended by itself
            with contextlib.suppress(*BEST_EFFORT):  # the live read still succeeds
                cache.store(
                    [encode(i) for i in items],
                    complete=natural and since is None,
                    since=since if natural else None,
                    generation=generation,
                    fetched_at=fetched_at,
                )
        return items

    @staticmethod
    def _read_from_top[T](read: SitePages[T], limit: int | None) -> list[T]:
        """The list from its first site page to its end or `limit`."""
        items: list[T] = []
        number, more = 1, True
        while more and not (limit and len(items) >= limit):
            found, more = read(number)
            items += found
            more = more and bool(found)
            number += 1
        return items[:limit] if limit else items

    @staticmethod
    def _read_from_token[T](
        read: SitePages[T], page: PageRequest, key: Callable[[T], object], site_page: int
    ) -> tuple[list[T], str] | None:
        """`page` and the next token, read from the site page where the token's item should be
        (`site_page` items each). None when the item is not there or on a page next to it: the
        list then has to be read from its top."""
        first = (page.offset - 1) // site_page + 1
        if first == 1:
            return None  # the read from the top is the same, and it is cached
        try:
            items, more = read(first)
            if page.find(items, key) is None and more and items and len(items) != site_page:
                site_page = len(items)  # the site's real page size
                moved = (page.offset - 1) // site_page + 1
                if moved != first:
                    first = moved
                    items, more = read(first)
        except (NotFoundError, UpstreamChangedError):
            return None  # possibly past the end of a list that got shorter
        last = first
        if page.find(items, key) is None and more:  # items were added above
            last += 1
            found, more = read(last)
            items = items + found
        if page.find(items, key) is None and first > 1:  # items were removed above
            first -= 1
            items = read(first)[0] + items
        start = page.find(items, key)
        if start is None:
            return None
        while more and len(items) - start <= page.size:  # one more tells that a page follows
            last += 1
            found, more = read(last)
            items = items + found
            more = more and bool(found)
        complete = len(items) - start <= page.size
        return page.cut(items, key, complete=complete, above=(first - 1) * site_page)

    def watchlist_page(
        self,
        page: PageRequest,
        refresh: bool = False,
        offline: Callable[[float | None], tuple[list[Movie], float] | None] | None = None,
    ) -> tuple[list[Movie], str]:
        """One page of the watchlist and the next page's token (`offline` as in
        `watchlist_read`)."""

        def key(movie: Movie) -> object:
            return movie.slug

        if page.after:
            saved, _, _ = self._saved_list(
                listcache.WATCHLIST, Movie.from_dict, page.end + 1, None, refresh, offline
            )
            if saved is not None:
                return page.cut(saved, key)
            found = self._read_from_token(self._watchlist_site_page, page, key, WATCHLIST_SITE_PAGE)
            if found is not None:
                return found
        return page.cut(self.watchlist_read(page.end, refresh, offline), key)

    def diary_page(
        self, since: str | None, page: PageRequest, refresh: bool = False
    ) -> tuple[list[DiaryEntry], str]:
        """One page of the diary entries on/after `since` and the next page's token."""

        def key(entry: DiaryEntry) -> object:
            return entry.page_key

        if since is not None:
            validate_date(since)
        if page.after:
            saved, _, _ = self._saved_list(
                listcache.DIARY, DiaryEntry.from_cache, page.end + 1, since, refresh
            )
            if saved is not None:
                return page.cut(saved, key)
            found = self._read_from_token(
                lambda number: self._diary_site_page(number, since), page, key, DIARY_SITE_PAGE
            )
            if found is not None:
                return found
        return page.cut(self.diary_read(since, page.end, refresh), key)

    def watchlist_read(
        self,
        limit: int,
        refresh: bool = False,
        offline: Callable[[float | None], tuple[list[Movie], float] | None] | None = None,
    ) -> list[Movie]:
        """Up to `limit + 1` watchlist movies (the extra one tells the list was cut).

        `offline(newest)` may serve the list without requests (see `lbxd.exportread`)."""
        if not self.username:
            raise AuthError("Credentials are required to read the watchlist")
        return self._read_list(
            "watchlist",
            Movie.from_dict,
            Movie.to_dict,
            self.watchlist_list,
            limit,
            None,
            refresh,
            offline,
        )

    def diary_read(self, since: str | None, limit: int, refresh: bool = False) -> list[DiaryEntry]:
        """Up to `limit + 1` diary entries on/after `since` (newest first)."""
        if since is not None:
            validate_date(since)
        if not self.username:
            raise AuthError("Credentials are required to read the diary")
        return self._read_list(
            "diary",
            DiaryEntry.from_cache,
            DiaryEntry.to_cache,
            lambda n: self.diary_list(since, n),
            limit,
            since,
            refresh,
        )

    def watchlist_add(self, value: str) -> Movie:
        """Add a movie to the watchlist; returns the movie."""
        return self._watchlist_write(value, "add-to-watchlist")

    def watchlist_remove(self, value: str) -> Movie:
        """Remove a movie from the watchlist; returns the movie."""
        return self._watchlist_write(value, "remove-from-watchlist")

    def _watchlist_write(self, value: str, action: str) -> Movie:
        found = self.get_movie(value)  # unknown slug -> exit 4 before any write
        before: int | None = None
        cache = self._list_cache(listcache.WATCHLIST)
        if cache is not None:
            with contextlib.suppress(*BEST_EFFORT):
                before = cache.snapshot()[0]
        self.write_sent = False
        try:
            self.post_json(
                f"/film/{found.slug}/{action}/",
                lambda token: {"__csrf": token},
                f"{action.replace('-', ' ')} for '{found.slug}'",
            )
        except (RequestException, LbxdError, OSError) as exc:
            # a write that left this process may have been applied (timeout, 5xx, malformed
            # answer, a refused retry): only an explicit rejection proves it was not
            if self.write_sent and not isinstance(exc, RejectedError | AuthError | NotFoundError):
                self._mark_export_stale()
                self._cache_update(listcache.WATCHLIST, ListCache.drop)
            raise
        self._mark_export_stale()
        add = action == "add-to-watchlist"
        self._cache_update(
            listcache.WATCHLIST,
            lambda c: c.write_through(before, found.to_dict() if add else None, found.slug or ""),
        )
        return found

    def _watchlist_site_page(self, number: int) -> tuple[list[Movie], bool]:
        """The movies of one watchlist page of the site, and whether another page follows."""
        if not self.username:
            raise AuthError("Credentials are required to read the watchlist")
        res = self._authed_page(
            f"/{quote(self.username, safe='')}/watchlist/page/{number}/", "watchlist"
        )
        return parse_watchlist_page(res.text)

    def watchlist_list(self, limit: int | None = None) -> list[Movie]:
        """List the account's watchlist, paginating until the end or `limit`."""
        return self._read_from_top(self._watchlist_site_page, limit)

    # export

    def download_export(self) -> bytes:
        """Download the data-export zip (needs a session)."""
        res = self.authed_request(
            lambda _token: self.get("/data/export"),
            logged_out=export_logged_out,
        )
        classify_status(res, what="data export")
        mime = content_type(res)
        if "text/html" in mime and challenge_page(res):
            raise BlockedError("Letterboxd served a challenge page for the data export")
        if "application/zip" not in mime:
            # Only status and content type are reported: never headers or cookies.
            raise UpstreamChangedError(
                "Data export did not return a zip archive",
                {"status_code": res.status_code, "content_type": mime},
            )
        return res.content

    def ensure_export(self, force: bool = False) -> ExportStatus:
        """Return the cached export's status, downloading it when missing, old or stale."""
        if self._account_dir is None:
            raise AuthError("Credentials are required to download the export")
        return export.ensure_export(self._account_dir, self.download_export, force=force)

    # diary

    def _diary_site_page(self, number: int, since: str | None) -> tuple[list[DiaryEntry], bool]:
        """The entries on/after `since` of one diary page of the site, and whether more follow."""
        if not self.username:
            raise AuthError("Credentials are required to read the diary")
        res = self._authed_page(
            f"/{quote(self.username, safe='')}/diary/films/page/{number}/", "diary"
        )
        entries, more = parse_diary_page(res.text)
        for index, entry in enumerate(entries):
            if since and entry.watched_on and entry.watched_on < since:
                return entries[:index], False
        return entries, more

    def diary_list(self, since: str | None = None, limit: int | None = None) -> list[DiaryEntry]:
        """List diary entries (newest first), stopping at `since` or `limit`."""
        if since is not None:
            validate_date(since)
        return self._read_from_top(lambda number: self._diary_site_page(number, since), limit)

    def diary_add(
        self,
        value: str,
        date: str | None = None,
        rating: float | None = None,
        liked: bool = False,
        rewatch: bool = False,
    ) -> DiaryEntry:
        """Create a diary entry (always dated, empty review, no tags)."""
        watched_on = _today() if date is None else validate_date(date)
        if rating is not None:
            validate_rating(rating)
        found = self.get_movie(value)
        res = self._authed_page(
            f"/csi/film/{found.slug}/sidebar-user-actions/?esiAllowUser=true",
            "diary sidebar",
            logged_out=sidebar_logged_out,
        )
        movie_id = parse_sidebar_movie_id(res.text)
        if movie_id is None:
            raise UpstreamChangedError("Diary sidebar markup changed: movie id not found")
        # never write against an id the movie page does not confirm
        if found.letterboxd_id is None or found.letterboxd_id != movie_id:
            raise UpstreamChangedError(
                "Diary sidebar movie id does not match the movie page",
                {"slug": found.slug},
            )
        movie_lid = parse_sidebar_movie_lid(res.text, movie_id)
        if movie_lid is None:
            raise UpstreamChangedError("Diary sidebar markup changed: movie LID not found")
        try:
            self._save_diary_entry(found.slug, movie_lid, watched_on, rating, liked, rewatch)
        except (RequestException, UnknownOutcomeError) as exc:
            # Letterboxd may have saved the entry before the connection or its server failed:
            # a blind retry could log the movie twice (exit 1, not the retryable exit 6)
            self._mark_export_stale()  # the history may have changed
            self._cache_update(listcache.DIARY, ListCache.drop)
            self._cache_update(listcache.WATCHLIST, ListCache.drop)  # logging may unlist it
            if isinstance(exc, UnknownOutcomeError):
                reason, details = exc.message, exc.details
            else:
                reason, details = "The connection failed", {"error": type(exc).__name__}
            raise UnknownOutcomeError(
                f"{reason}, so the diary entry for '{found.slug}' may or may not be saved. "
                "Read the fresh diary with `lbxd diary list --refresh`, and add the entry again "
                "only if it is missing",
                {"slug": found.slug, **details},
            ) from exc
        self._mark_export_stale()
        # logging a movie can also take it off the watchlist
        self._cache_update(listcache.DIARY, ListCache.drop)
        self._cache_update(listcache.WATCHLIST, ListCache.drop)
        return DiaryEntry(found, watched_on, rating, liked, rewatch)

    def _save_diary_entry(
        self,
        slug: str,
        movie_lid: str,
        watched_on: str,
        rating: float | None,
        liked: bool,
        rewatch: bool,
    ) -> None:
        # The page's diary form posts to the site API, not to its HTML `action`
        # (`/s/save-diary-entry` answers 404 now). The body mirrors the browser client's
        # `_composeCreateLogEntryRequest`: the movie is its LID, the rating is out of 5 and
        # left out when unrated, and a dated entry carries `diaryDetails`.
        body: dict[str, Any] = {
            "productionId": movie_lid,
            "diaryDetails": {"diaryDate": watched_on, "rewatch": rewatch},
            "tags": [],
            "like": liked,
        }
        if rating:
            body["rating"] = rating
        # never retried: a repeated create could log the movie twice
        self.post_api("/production-log-entries", body, f"diary entry for '{slug}'")

    # TMDB id -> movie

    def resolve_tmdb_id(self, tmdb_id: int) -> str | None:
        """Slug of the Letterboxd movie for a TMDB movie id, or None when there is none.

        `/tmdb/<id>/` redirects to the movie page; no redirect or a 404 means no match.
        """
        res = self._send(
            "GET",
            f"{BASE_URL}/tmdb/{int(tmdb_id)}/",
            kind="read",
            retry=True,
            allow_redirects=False,
        )
        if res.status_code == 404:
            return None
        slug = _redirect_slug(res)
        if slug is None:
            # 403/429/5xx and challenge pages are transient failures, not "no match"
            # (misses are cached for 30 days)
            classify_status(res, what="TMDB id lookup")
            reject_challenge(res, "TMDB id lookup")
        return slug
