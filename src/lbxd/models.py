"""Shared record types for movies and diary entries."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


def _finite(value: int | float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


@dataclass
class Movie:
    slug: str | None
    title: str
    year: int | None = None
    directors: list[str] = field(default_factory=list)
    url: str | None = None
    letterboxd_id: str | None = None
    tmdb_id: int | None = None
    # Not part of the output: used by the movie cache.
    tmdb_category: str | None = None
    short_id: str | None = None

    def to_dict(self, *, include_tmdb: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "slug": self.slug,
            "title": self.title,
            "year": self.year,
            "directors": list(self.directors),
            "url": self.url,
            "letterboxd_id": self.letterboxd_id,
        }
        if include_tmdb and self.tmdb_id is not None:
            data["tmdb_id"] = self.tmdb_id
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Movie:
        """Inverse of `to_dict` (raises KeyError/TypeError/ValueError on malformed data)."""
        slug, title, year = data["slug"], data["title"], data["year"]
        directors, url, lid = data["directors"], data["url"], data["letterboxd_id"]
        tmdb_id = data.get("tmdb_id")
        if not isinstance(title, str):
            raise TypeError("title")
        if year is not None and (isinstance(year, bool) or not isinstance(year, int)):
            raise TypeError("year")
        if not isinstance(directors, list) or not all(isinstance(d, str) for d in directors):
            raise TypeError("directors")
        for name, value in (("slug", slug), ("url", url), ("letterboxd_id", lid)):
            if value is not None and not isinstance(value, str):
                raise TypeError(name)
        if tmdb_id is not None and (isinstance(tmdb_id, bool) or not isinstance(tmdb_id, int)):
            raise TypeError("tmdb_id")
        return cls(
            slug=slug,
            title=title,
            year=year,
            directors=list(directors),
            url=url,
            letterboxd_id=lid,
            tmdb_id=tmdb_id,
        )


@dataclass
class DiaryEntry:
    """One logged viewing. `entry_id` is Letterboxd's id of it, None when unknown (an entry
    just added); it is kept in the cache and left out of the output."""

    movie: Movie
    watched_on: str | None = None
    rating: float | None = None
    liked: bool = False
    rewatch: bool = False
    entry_id: str | None = None

    @property
    def page_key(self) -> tuple[str | None, str | None]:
        """The entry's place in the diary. The date is part of it because a new date moves the
        entry: paging on from its new place would skip or repeat others."""
        return self.entry_id, self.watched_on

    def to_dict(self) -> dict[str, Any]:
        return {
            "movie": self.movie.to_dict(),
            "watched_on": self.watched_on,
            "rating": self.rating,
            "liked": self.liked,
            "rewatch": self.rewatch,
        }

    def to_cache(self) -> dict[str, Any]:
        """`to_dict` plus the entry id."""
        return {**self.to_dict(), "entry_id": self.entry_id}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DiaryEntry:
        """Inverse of `to_dict` (raises KeyError/TypeError/ValueError on malformed data)."""
        watched_on, rating = data["watched_on"], data["rating"]
        liked, rewatch = data["liked"], data["rewatch"]
        if watched_on is not None and not isinstance(watched_on, str):
            raise TypeError("watched_on")
        if rating is not None and (
            isinstance(rating, bool) or not isinstance(rating, int | float) or not _finite(rating)
        ):
            raise ValueError("rating")
        if not isinstance(liked, bool) or not isinstance(rewatch, bool):
            raise TypeError("liked/rewatch")
        return cls(
            movie=Movie.from_dict(data["movie"]),
            watched_on=watched_on,
            rating=rating,
            liked=liked,
            rewatch=rewatch,
        )

    @classmethod
    def from_cache(cls, data: dict[str, Any]) -> DiaryEntry:
        """Inverse of `to_cache`; an entry cached without an id is malformed."""
        entry_id = data["entry_id"]
        if not isinstance(entry_id, str) or not entry_id:
            raise TypeError("entry_id")
        entry = cls.from_dict(data)
        entry.entry_id = entry_id
        return entry
