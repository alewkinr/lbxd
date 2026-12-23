"""Taste digest and recommendation candidates from export data, the movie cache and TMDB."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from lbxd.export import ExportData
from lbxd.models import Movie
from lbxd.moviecache import MovieCache
from lbxd.output import NotFoundError
from lbxd.paging import PageRequest
from lbxd.tmdb import TmdbClient

SEED_LIMIT = 20
SEED_MIN_RATING = 4.0
TOP_RATED_LIMIT = 20
RECENT_LIMIT = 20
DIRECTOR_LIMIT = 10
DEFAULT_CANDIDATE_PAGE_SIZE = 20


def _rating_key(rating: float) -> str:
    return f"{rating:g}"


def build_profile(export: ExportData, movies: MovieCache) -> dict[str, Any]:
    """Counts, rating histogram, top-rated and recent movies, most-watched directors."""
    histogram = Counter(r.rating for r in export.ratings)
    distribution = {_rating_key(r): histogram[r] for r in sorted(histogram)}

    # highest rating first; within a rating, the most recently rated first
    top_rated = sorted(export.ratings, key=lambda r: r.date, reverse=True)
    top_rated.sort(key=lambda r: r.rating, reverse=True)

    recent = sorted(export.diary, key=lambda d: d.watched_date, reverse=True)

    watched_slugs = {w.slug for w in export.watched if w.slug}
    directors: Counter[str] = Counter()
    for slug in sorted(watched_slugs):
        movie = movies.by_slug(slug)
        if movie is not None:
            directors.update(set(movie.directors))

    return {
        "counts": {
            "watched": len(export.watched),
            "rated": len(export.ratings),
            "diary_entries": len(export.diary),
            "rewatches": sum(1 for d in export.diary if d.rewatch),
            "watchlist": len(export.watchlist),
        },
        "rating_distribution": distribution,
        "average_rating": (
            round(sum(r.rating for r in export.ratings) / len(export.ratings), 2)
            if export.ratings
            else None
        ),
        "top_rated": [
            {"slug": r.slug, "title": r.name, "year": r.year, "rating": r.rating}
            for r in top_rated[:TOP_RATED_LIMIT]
        ],
        "recent_watches": [
            {
                "slug": d.slug,
                "title": d.name,
                "year": d.year,
                "watched_on": d.watched_date,
                "rating": d.rating,
                "rewatch": d.rewatch,
            }
            for d in recent[:RECENT_LIMIT]
        ],
        "top_directors": [
            {"director": name, "movies": count}
            for name, count in sorted(directors.items(), key=lambda kv: (-kv[1], kv[0]))[
                :DIRECTOR_LIMIT
            ]
        ],
    }


def _year_from_release_date(release_date: Any) -> int | None:
    text = str(release_date or "")[:4]
    return int(text) if text.isdigit() else None


def select_seeds(export: ExportData, movies: MovieCache) -> list[tuple[str, int]]:
    """Up to SEED_LIMIT `(slug, tmdb_id)` seeds: movies rated >= 4.0, most recently rated first."""
    rated = sorted(
        ((r.slug, r.date) for r in export.ratings if r.slug and r.rating >= SEED_MIN_RATING),
        key=lambda pair: pair[1],
        reverse=True,
    )
    seeds: list[tuple[str, int]] = []
    seen: set[str] = set()
    for slug, _date in rated:
        if len(seeds) >= SEED_LIMIT:
            break
        if slug in seen:
            continue
        seen.add(slug)
        movie = movies.by_slug(slug)
        if movie is None or movie.tmdb_id is None or movie.tmdb_category == "tv":
            continue
        seeds.append((slug, movie.tmdb_id))
    return seeds


@dataclass
class _Candidate:
    """A TMDB movie suggested for one or more seeds (`because` lists their slugs)."""

    tmdb_id: int
    title: str
    year: int | None
    overview: str
    vote_average: float | None
    because: list[str] = field(default_factory=list)

    @classmethod
    def from_result(cls, tmdb_id: int, result: dict[str, Any]) -> _Candidate:
        return cls(
            tmdb_id=tmdb_id,
            title=str(result.get("title") or ""),
            year=_year_from_release_date(result.get("release_date")),
            overview=result.get("overview") or "",
            vote_average=result.get("vote_average"),
        )

    def rank_key(self) -> tuple[int, float, int]:
        """Most seeds first, then best vote, then id (a stable tie-break)."""
        return (-len(self.because), -float(self.vote_average or 0), self.tmdb_id)


def _collect_candidates(tmdb: TmdbClient, seeds: list[tuple[str, int]]) -> dict[int, _Candidate]:
    """TMDB recommendations and similar movies of every seed, keyed by TMDB id."""
    seed_ids = {tmdb_id for _, tmdb_id in seeds}
    found: dict[int, _Candidate] = {}
    for slug, tmdb_id in seeds:
        try:
            results = [*tmdb.recommendations(tmdb_id), *tmdb.similar(tmdb_id)]
        except NotFoundError:
            continue  # TMDB no longer knows this seed
        pointed: dict[int, dict[str, Any]] = {}
        for result in results:
            cid = result.get("id")
            if isinstance(cid, int) and cid not in seed_ids:
                pointed.setdefault(cid, result)
        for cid, result in pointed.items():
            found.setdefault(cid, _Candidate.from_result(cid, result)).because.append(slug)
    return found


def _seen_slugs(export: ExportData) -> set[str]:
    return {
        s.slug for group in (export.watched, export.ratings, export.diary) for s in group if s.slug
    }


def _candidate_row(
    candidate: _Candidate, movie: Movie | None, tmdb: TmdbClient, on_watchlist: bool
) -> dict[str, Any]:
    """The output row of a candidate; `movie` is its Letterboxd match, if any."""
    try:
        details = tmdb.movie(candidate.tmdb_id)
    except NotFoundError:
        details = {}
    matched = movie is not None
    if movie is None:
        movie = Movie(slug=None, title=candidate.title, year=candidate.year)
    return {
        "movie": movie.to_dict(),
        "tmdb_id": candidate.tmdb_id,
        "overview": details.get("overview") or candidate.overview,
        "genres": [g["name"] for g in details.get("genres") or [] if "name" in g],
        "vote_average": candidate.vote_average,
        "because_of": candidate.because,
        "letterboxd_match": matched,
        "on_watchlist": on_watchlist,
    }


def recommend_candidates(
    export: ExportData, tmdb: TmdbClient, movies: MovieCache, page: PageRequest
) -> tuple[list[dict[str, Any]], str]:
    """A page of TMDB recommendations for the seeds, minus everything already seen, ranked,
    and the next page's token."""
    found = _collect_candidates(tmdb, select_seeds(export, movies))
    ranked = sorted(found.values(), key=_Candidate.rank_key)

    seen_slugs = _seen_slugs(export)
    seen_tmdb_ids = movies.cached_tmdb_ids(seen_slugs)
    watchlist_slugs = {w.slug for w in export.watchlist if w.slug}

    unseen: list[tuple[_Candidate, Movie | None]] = []
    for candidate in ranked:
        if len(unseen) > page.end:
            break  # one more than needed: there is a next page
        if candidate.tmdb_id in seen_tmdb_ids:
            continue  # already watched, known without a Letterboxd lookup
        movie = movies.by_tmdb_id(candidate.tmdb_id)
        if movie is not None and movie.slug in seen_slugs:
            continue
        unseen.append((candidate, movie))
    chosen, token = page.cut(unseen, lambda pair: pair[0].tmdb_id)
    rows = [
        _candidate_row(c, movie, tmdb, movie is not None and movie.slug in watchlist_slugs)
        for c, movie in chosen
    ]
    return rows, token
