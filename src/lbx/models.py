"""Shared record types for movies and diary entries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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


@dataclass
class DiaryEntry:
    movie: Movie
    watched_on: str | None = None
    rating: float | None = None
    liked: bool = False
    rewatch: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "movie": self.movie.to_dict(),
            "watched_on": self.watched_on,
            "rating": self.rating,
            "liked": self.liked,
            "rewatch": self.rewatch,
        }
