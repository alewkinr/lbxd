"""Export-backed watchlist reads: the cached Letterboxd export served without requests.

Lives outside `letterboxd/` because it joins the export with the movie cache; the CLI passes
`watchlist_offline(client)` to `LetterboxdClient.watchlist_read` as its `offline` source.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from lbxd import export, listcache, moviecache
from lbxd.letterboxd import LetterboxdClient, movie_url
from lbxd.models import Movie
from lbxd.moviecache import MovieCache


def watchlist_offline(
    client: LetterboxdClient,
) -> Callable[[float | None], tuple[list[Movie], float] | None]:
    """An `offline` source for `watchlist_read` bound to `client`'s account."""

    def read(newest: float | None) -> tuple[list[Movie], float] | None:
        """The watchlist from the cached export at no request cost, or None.

        Used only when the export is fresh, every row's short link is already known locally,
        and the export is not older than the newest list-cache read (so it is not older data
        than a recent `--refresh`). Newest added first.
        """
        account_dir = client.account_path
        if account_dir is None:
            return None
        try:
            movies = MovieCache(client, moviecache.movies_db_path(), account_dir=account_dir)
            try:
                found = export.watchlist_if_fresh(account_dir, movies.cached_slug_for_uri)
            finally:
                movies.close()
        except (OSError, sqlite3.Error):
            return None
        if found is None or not found.resolved:
            return None
        as_of = found.downloaded_at.timestamp()
        if as_of > listcache.now():
            return None  # dated in the future (clock stepped back): never authoritative
        if newest is not None and as_of < newest:
            return None
        # the file lists a day's rows oldest first, live lists newest first
        rows = sorted(reversed(found.rows), key=lambda r: r.date, reverse=True)
        return [
            Movie(slug=r.slug, title=r.name, year=r.year, url=movie_url(r.slug or "")) for r in rows
        ], as_of

    return read
