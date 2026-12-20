"""Letterboxd client: movie, search, watchlist, diary, export and TMDB lookups.

Scraping is ported from the original letterboxd_stats tool (MIT, (c) 2024 mBaratta96);
see LICENCE.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from curl_cffi.requests.exceptions import RequestException

from lbx import export, listcache
from lbx.export import ExportStatus
from lbx.letterboxd.parsers import (
    parse_diary_page,
    parse_movie_page,
    parse_search_results,
    parse_sidebar_movie_id,
    parse_watchlist_page,
    to_half_stars,
    validate_date,
    validate_rating,
)
from lbx.letterboxd.session import (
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
from lbx.letterboxd.urls import BASE_URL, SHORT_HOST, movie_url, short_url, slug_from_url
from lbx.listcache import ListCache, ListRead
from lbx.models import DiaryEntry, Movie
from lbx.output import (
    AuthError,
    BlockedError,
    LbxError,
    NotFoundError,
    UpstreamChangedError,
    UsageError,
)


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

    def search(self, query: str, limit: int | None = None) -> list[Movie]:
        """Search movies by free text; raises NotFoundError when nothing matches."""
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
        return movies[:limit] if limit else movies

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
            try:
                export.mark_stale(self._account_dir)
            except OSError:
                pass

    def _list_cache(self, name: str) -> ListCache | None:
        return ListCache(self._account_dir, name) if self._account_dir is not None else None

    def _cache_update(self, name: str, update: Callable[[ListCache], None]) -> None:
        """Best effort write-through: the write already succeeded, so a cache failure
        must not turn it into an error (a retry could duplicate the write)."""
        cache = self._list_cache(name)
        if cache is None:
            return
        try:
            update(cache)
        except (OSError, LbxError):
            pass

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
    ) -> ListRead[T]:
        """Up to `limit + 1` items, from the list cache when it can serve them."""
        want = limit + 1
        cache = self._list_cache(name)
        generation: int | None = None
        newest: float | None = None
        if cache is not None:
            try:
                if not refresh:
                    hit = cache.serve(want, since)
                    if hit is not None:
                        return ListRead([decode(i) for i in hit[0]], "cache", listcache.iso(hit[1]))
                generation = cache.generation()
                newest = cache.fetched_at()
            except (OSError, LbxError, KeyError, TypeError, ValueError):
                cache = None  # unusable cache: read live and do not store
        if offline is not None and not refresh:
            exported = offline(newest)
            if exported is not None:
                items, as_of = exported
                if cache is not None and generation is not None:
                    try:  # the whole list: every later read can be served from it
                        cache.store(
                            [encode(i) for i in items],
                            complete=True,
                            since=None,
                            generation=generation,
                            fetched_at=as_of,
                        )
                    except (OSError, LbxError):
                        pass
                return ListRead(items[:want], "export", listcache.iso(as_of))
        items = fetch(want)
        fetched_at = listcache._now()
        if cache is not None and generation is not None:
            natural = len(items) < want  # the list (or the --since window) ended by itself
            try:
                cache.store(
                    [encode(i) for i in items],
                    complete=natural and since is None,
                    since=since if natural else None,
                    generation=generation,
                    fetched_at=fetched_at,
                )
            except (OSError, LbxError):
                pass
        return ListRead(items, "live", listcache.iso(fetched_at))

    def watchlist_read(self, limit: int, refresh: bool = False) -> ListRead[Movie]:
        """Up to `limit + 1` watchlist movies (the extra one tells the list was cut)."""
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
            self._export_watchlist,
        )

    def _export_watchlist(self, newest: float | None) -> tuple[list[Movie], float] | None:
        """The watchlist from the cached export at no request cost, or None.

        Used only when the export is fresh, every row's short link is already known locally,
        and the export is not older than the newest list-cache read (so it is not older data
        than a recent `--refresh`). Newest added first.
        """
        if self._account_dir is None:
            return None
        from lbx.moviecache import MovieCache, movies_db_path  # lazy: moviecache imports us

        try:
            movies = MovieCache(self, movies_db_path(), account_dir=self._account_dir)
            try:
                found = export.watchlist_if_fresh(self._account_dir, movies.cached_slug_for_uri)
            finally:
                movies.close()
        except (OSError, sqlite3.Error):
            return None
        if found is None or not found.resolved:
            return None
        as_of = found.downloaded_at.timestamp()
        if newest is not None and as_of < newest:
            return None
        rows = sorted(found.rows, key=lambda r: r.date, reverse=True)
        return [
            Movie(slug=r.slug, title=r.name, year=r.year, url=movie_url(r.slug or "")) for r in rows
        ], as_of

    def diary_read(
        self, since: str | None, limit: int, refresh: bool = False
    ) -> ListRead[DiaryEntry]:
        """Up to `limit + 1` diary entries on/after `since` (newest first)."""
        if since is not None:
            validate_date(since)
        if not self.username:
            raise AuthError("Credentials are required to read the diary")
        return self._read_list(
            "diary",
            DiaryEntry.from_dict,
            DiaryEntry.to_dict,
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
        self.post_json(
            f"/film/{found.slug}/{action}/",
            lambda token: {"__csrf": token},
            f"{action.replace('-', ' ')} for '{found.slug}'",
        )
        self._mark_export_stale()
        if action == "add-to-watchlist":
            self._cache_update(listcache.WATCHLIST, lambda c: c.prepend(found.to_dict()))
        else:
            self._cache_update(listcache.WATCHLIST, lambda c: c.remove(found.slug or ""))
        return found

    def watchlist_list(self, limit: int | None = None) -> list[Movie]:
        """List the account's watchlist, paginating until the end or `limit`."""
        if not self.username:
            raise AuthError("Credentials are required to read the watchlist")
        movies: list[Movie] = []
        page = 1
        while True:
            res = self._authed_page(
                f"/{quote(self.username, safe='')}/watchlist/page/{page}/", "watchlist"
            )
            page_movies, has_next = parse_watchlist_page(res.text)
            movies.extend(page_movies)
            if (limit and len(movies) >= limit) or not has_next or not page_movies:
                break
            page += 1
        return movies[:limit] if limit else movies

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

    def diary_list(self, since: str | None = None, limit: int | None = None) -> list[DiaryEntry]:
        """List diary entries (newest first), stopping at `since` or `limit`."""
        if since is not None:
            validate_date(since)
        if not self.username:
            raise AuthError("Credentials are required to read the diary")
        entries: list[DiaryEntry] = []
        page = 1
        done = False
        while not done:
            res = self._authed_page(
                f"/{quote(self.username, safe='')}/diary/films/page/{page}/", "diary"
            )
            page_entries, has_next = parse_diary_page(res.text)
            for entry in page_entries:
                if since and entry.watched_on and entry.watched_on < since:
                    done = True
                    break
                entries.append(entry)
                if limit and len(entries) >= limit:
                    done = True
                    break
            if not has_next or not page_entries:
                break
            page += 1
        return entries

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
        # UNVERIFIED against a real account: payload field names and value formats
        # (rating 0-10 half-stars, "true"/"false" strings) are reconstructed, not captured.
        try:
            self._save_diary_entry(found.slug, movie_id, watched_on, rating, liked, rewatch)
        except RequestException as exc:
            # the request may have reached Letterboxd before the connection failed: a
            # blind retry could log the film twice (exit 1, not the retryable exit 6)
            self._mark_export_stale()  # the history may have changed
            self._cache_update(listcache.DIARY, ListCache.drop)
            raise LbxError(
                f"Diary entry for '{found.slug}' may or may not have been saved "
                "(network failure while submitting); check `lbx diary list` before retrying",
                {"outcome": "unknown", "slug": found.slug, "error": type(exc).__name__},
            ) from exc
        self._mark_export_stale()
        # logging a movie can also take it off the watchlist
        self._cache_update(listcache.DIARY, ListCache.drop)
        self._cache_update(listcache.WATCHLIST, ListCache.drop)
        return DiaryEntry(found, watched_on, rating, liked, rewatch)

    def _save_diary_entry(
        self,
        slug: str,
        movie_id: str,
        watched_on: str,
        rating: float | None,
        liked: bool,
        rewatch: bool,
    ) -> None:
        self.post_json(
            "/s/save-diary-entry",
            lambda token: {
                "filmId": movie_id,
                "specifiedDate": _bool_str(True),
                "viewingDateStr": watched_on,
                "rating": to_half_stars(rating),
                "liked": _bool_str(liked),
                "review": "",
                "containsSpoilers": _bool_str(False),
                "rewatch": _bool_str(rewatch),
                "__csrf": token,
            },
            f"diary entry for '{slug}'",
            retry=False,  # a repeated save could log the movie twice
        )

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
