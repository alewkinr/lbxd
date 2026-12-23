"""`movies.sqlite`: cache of public movie data keyed by slug, short id and TMDB id."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Protocol

from lbxd import config
from lbxd.letterboxd import movie_url, short_id_from_uri, short_url
from lbxd.models import Movie
from lbxd.output import NotFoundError

MISS_TTL = 30 * 24 * 3600.0  # seconds a negative result is trusted
_CHUNK = 500  # slugs per IN (...) query, well under SQLite's variable limit
_MOVIE_ONLY = "(tmdb_category IS NULL OR tmdb_category = 'movie')"  # TV entries never match

_SCHEMA = """
CREATE TABLE IF NOT EXISTS movies (
    slug TEXT PRIMARY KEY,
    letterboxd_lid TEXT,
    letterboxd_id TEXT,
    tmdb_id INTEGER,
    tmdb_category TEXT,
    title TEXT NOT NULL,
    year INTEGER,
    directors TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS movies_lid ON movies(letterboxd_lid);
CREATE INDEX IF NOT EXISTS movies_tmdb ON movies(tmdb_id);
CREATE TABLE IF NOT EXISTS misses (
    kind TEXT NOT NULL, key TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (kind, key)
);
"""

# Diary-entry ids resolve to movies only for the account that logged them, so that
# mapping lives apart from the shared public movie data (a per-account database).
_ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS acct.short_ids (short_id TEXT PRIMARY KEY, slug TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS acct.misses (
    kind TEXT NOT NULL, key TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (kind, key)
);
"""


ACCOUNT_DB = "short_ids.sqlite"


def _private_file(path: Path) -> None:
    """Create `path` if missing and make it owner-only (0600)."""
    os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
    os.chmod(path, 0o600)


def movies_db_path() -> Path:
    """The shared public movie database as the client opens it (patched in tests)."""
    return config.cache_dir() / "movies.sqlite"


class MovieSource(Protocol):
    """The Letterboxd lookups the cache needs (`LetterboxdClient` provides them)."""

    def get_movie(self, value: str) -> Movie: ...

    def resolve_tmdb_id(self, tmdb_id: int) -> str | None: ...


class MovieCache:
    """Cache over a Letterboxd client (`get_movie`, `resolve_tmdb_id`).

    A miss fetches the movie page once; negative results (no Letterboxd match) are
    cached too, for 30 days. Network lookups are paced by the client's shared pacer.
    """

    def __init__(
        self,
        client: MovieSource,
        path: Path | None = None,
        *,
        account_dir: Path | None = None,
        wall: Callable[[], float] = time.time,
    ):
        self.client = client
        self.path = path if path is not None else config.cache_dir() / "movies.sqlite"
        self._wall = wall
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private_file(self.path)
        self._db = sqlite3.connect(self.path)
        columns = [r[1] for r in self._db.execute("PRAGMA table_info(misses)")]
        if columns and "at" not in columns:  # pre-TTL schema: its misses are untimed
            self._db.execute("DROP TABLE misses")
        self._db.executescript(_SCHEMA)
        self._drop_shared_short_ids()
        if account_dir is None:
            self._db.execute("ATTACH DATABASE ':memory:' AS acct")
        else:
            account_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            account_db = account_dir / ACCOUNT_DB
            _private_file(account_db)
            self._db.execute("ATTACH DATABASE ? AS acct", (str(account_db),))
        self._db.executescript(_ACCOUNT_SCHEMA)

    def _drop_shared_short_ids(self) -> None:
        """Older versions kept diary-entry ids (and their misses) in the shared database."""
        self._db.execute("DELETE FROM misses WHERE kind = 'short_id'")
        self._db.commit()
        if self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'short_ids'"
        ).fetchone():
            self._db.execute("DROP TABLE short_ids")
            self._db.commit()
            self._db.execute("VACUUM")  # free pages would otherwise keep the old rows

    def close(self) -> None:
        self._db.close()

    # storage

    def _row(self, where: str, arg: Any) -> Movie | None:
        row = self._db.execute(
            "SELECT slug, letterboxd_lid, letterboxd_id, tmdb_id, tmdb_category, title, year,"
            f" directors FROM movies WHERE {where}",
            (arg,),
        ).fetchone()
        if row is None:
            return None
        slug, lid, lb_id, tmdb_id, category, title, year, directors = row
        return Movie(
            slug=slug,
            title=title,
            year=year,
            directors=json.loads(directors),
            url=movie_url(slug),
            letterboxd_id=lb_id,
            tmdb_id=tmdb_id,
            tmdb_category=category,
            short_id=lid,
        )

    def _store(self, movie: Movie) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO movies VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    movie.slug,
                    movie.short_id,
                    movie.letterboxd_id,
                    movie.tmdb_id,
                    movie.tmdb_category,
                    movie.title,
                    movie.year,
                    json.dumps(movie.directors),
                ),
            )

    @staticmethod
    def _misses_table(kind: str) -> str:
        """Short ids may be the account's diary-entry ids: their misses stay per account."""
        return "acct.misses" if kind == "short_id" else "misses"

    def _missed(self, kind: str, key: str) -> bool:
        row = self._db.execute(
            f"SELECT at FROM {self._misses_table(kind)} WHERE kind = ? AND key = ?", (kind, key)
        ).fetchone()
        return row is not None and self._wall() - row[0] < MISS_TTL

    def _miss(self, kind: str, key: str) -> None:
        with self._db:
            self._db.execute(
                f"INSERT OR REPLACE INTO {self._misses_table(kind)} VALUES (?, ?, ?)",
                (kind, key, self._wall()),
            )

    def _fetch(self, value: str) -> Movie | None:
        try:
            return self.client.get_movie(value)
        except NotFoundError:
            return None

    def _lookup(
        self, kind: str, key: str, cached: Movie | None, fetch: Callable[[], Movie | None]
    ) -> Movie | None:
        """cache -> remembered miss -> fetch (a None result is remembered as a miss)."""
        if cached is not None:
            return cached
        if self._missed(kind, key):
            return None
        movie = fetch()
        if movie is None:
            self._miss(kind, key)
        return movie

    # lookups

    def by_slug(self, slug: str) -> Movie | None:
        def fetch() -> Movie | None:
            movie = self._fetch(slug)
            if movie is not None:
                self._store(movie)
            return movie

        return self._lookup("slug", slug, self._row("slug = ?", slug), fetch)

    def cached_slug(self, short_id: str) -> str | None:
        """Slug for a boxd.it short id known to the shared movies table or the account's
        `short_ids`; never touches the network."""
        row = self._db.execute(
            "SELECT slug FROM movies WHERE letterboxd_lid = ?", (short_id,)
        ).fetchone()
        if row is None:
            row = self._db.execute(
                "SELECT slug FROM acct.short_ids WHERE short_id = ?", (short_id,)
            ).fetchone()
        return row[0] if row else None

    def cached_slug_for_uri(self, uri: str) -> str | None:
        """Cache-only resolver for export rows (None when unknown)."""
        short_id = short_id_from_uri(uri)
        return self.cached_slug(short_id) if short_id else None

    def by_short_id(self, short_id: str) -> Movie | None:
        """Movie behind a boxd.it short id; every id that resolves is remembered, so
        ids that are not the film's own (diary entries) are fetched only once."""
        cached = self._row("letterboxd_lid = ?", short_id)
        if cached is None:
            row = self._db.execute(
                "SELECT slug FROM acct.short_ids WHERE short_id = ?", (short_id,)
            ).fetchone()
            cached = self._row("slug = ?", row[0]) if row else None

        def fetch() -> Movie | None:
            movie = self._fetch(short_url(short_id))
            if movie is None:
                return None
            if movie.short_id is None:
                movie.short_id = short_id
            self._store(movie)
            with self._db:
                self._db.execute(
                    "INSERT OR REPLACE INTO acct.short_ids VALUES (?, ?)", (short_id, movie.slug)
                )
            return movie

        return self._lookup("short_id", short_id, cached, fetch)

    def by_tmdb_id(self, tmdb_id: int) -> Movie | None:
        """The Letterboxd movie for a TMDB movie id (TV entries are never matched)."""
        cached = self._row(f"tmdb_id = ? AND {_MOVIE_ONLY}", tmdb_id)

        def fetch() -> Movie | None:
            slug = self.client.resolve_tmdb_id(tmdb_id)
            movie = self.by_slug(slug) if slug else None
            if movie is None or movie.tmdb_category == "tv":
                return None
            if movie.tmdb_id is None:
                movie.tmdb_id, movie.tmdb_category = tmdb_id, "movie"
                self._store(movie)
            return movie

        return self._lookup("tmdb_id", str(tmdb_id), cached, fetch)

    def cached_tmdb_ids(self, slugs: Iterable[str]) -> set[int]:
        """TMDB movie ids of already-cached movies among `slugs` (no network)."""
        slug_list = list(slugs)
        ids: set[int] = set()
        for i in range(0, len(slug_list), _CHUNK):
            chunk = slug_list[i : i + _CHUNK]
            marks = ",".join("?" * len(chunk))
            rows = self._db.execute(
                f"SELECT tmdb_id FROM movies WHERE tmdb_id IS NOT NULL AND {_MOVIE_ONLY}"
                f" AND slug IN ({marks})",
                chunk,
            )
            ids.update(r[0] for r in rows)
        return ids

    def slug_for_uri(self, uri: str) -> str | None:
        """Resolver for export rows: a boxd.it URI to a slug (None when unknown)."""
        short_id = short_id_from_uri(uri)
        if short_id is None:
            return None
        movie = self.by_short_id(short_id)
        return movie.slug if movie else None
