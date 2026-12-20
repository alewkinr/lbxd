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

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Movie:
        """Inverse of `to_dict` (raises KeyError/TypeError/ValueError on malformed data)."""
        return cls(
            slug=data["slug"],
            title=data["title"],
            year=data["year"],
            directors=[str(d) for d in data["directors"]],
            url=data["url"],
            letterboxd_id=data["letterboxd_id"],
            tmdb_id=data.get("tmdb_id"),
        )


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

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DiaryEntry:
        """Inverse of `to_dict` (raises KeyError/TypeError/ValueError on malformed data)."""
        return cls(
            movie=Movie.from_dict(data["movie"]),
            watched_on=data["watched_on"],
            rating=data["rating"],
            liked=bool(data["liked"]),
            rewatch=bool(data["rewatch"]),
        )
