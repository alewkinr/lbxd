"""Pure parsers and validators for Letterboxd pages (tested against fixtures)."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Any

from lxml import html as lxml_html

from lbxd.letterboxd.urls import FILM_PATH_RE, movie_url
from lbxd.models import DiaryEntry, Movie
from lbxd.output import UpstreamChangedError, UsageError

HALF_STARS_PER_STAR = 2  # Letterboxd stores ratings as 0-10 half stars
MAX_RATING = 5.0
_TITLE_YEAR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)$")
_ENTRY_ID_RE = re.compile(r"[0-9]+")
_DIARY_DATE_RE = re.compile(r"/diary/films/for/(\d{4})/(\d{2})/(\d{2})(?:/|$)")
_FILM_UID_RE = re.compile(r"film:(\d+)")
_RATED_RE = re.compile(r"\brated-(\d+)\b")
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _text(el: Any) -> str:
    return " ".join(el.text_content().split())


def _split_title_year(full_name: str) -> tuple[str, int | None]:
    """Split "Title (1954)" into ("Title", 1954); no year suffix gives (name, None)."""
    m = _TITLE_YEAR_RE.match(full_name)
    return (m.group(1), int(m.group(2))) if m else (full_name, None)


def _ids_from_identifier(raw: str | None) -> tuple[str | None, str | None]:
    """(letterboxd_id, short_id) from a `production:identifier`/`data-postered-identifier`."""
    try:
        info = json.loads(raw or "{}")
        short_id = info.get("lid")
        uid = info.get("uid") or ""
    except (ValueError, AttributeError):
        return None, None
    return (uid.split(":", 1)[1] if ":" in uid else None), short_id


def _has_next(doc: Any) -> bool:
    return bool(doc.xpath("//*[contains(@class, 'pagination')]//a[contains(@class, 'next')]"))


def _directors(links: list[Any]) -> list[str]:
    names: list[str] = []
    for a in links:
        name = _text(a)
        if name and name not in names:
            names.append(name)
    return names


def _poster_movie(poster: Any, page: str) -> Movie:
    """Movie from a poster element carrying slug, display name and identifier attributes."""
    slug = poster.get("data-item-slug")
    full_name = " ".join((poster.get("data-item-full-display-name") or "").split())
    if not slug or not full_name:
        raise UpstreamChangedError(f"{page} page markup changed: item without slug or name")
    title, year = _split_title_year(full_name)
    letterboxd_id, short_id = _ids_from_identifier(poster.get("data-postered-identifier"))
    return Movie(
        slug=slug,
        title=title,
        year=year,
        url=movie_url(slug),
        letterboxd_id=letterboxd_id,
        short_id=short_id,
    )


def parse_movie_page(html_text: str) -> Movie:
    """Parse a public movie page into a Movie (TMDB id/category included when linked)."""
    try:
        doc = lxml_html.fromstring(html_text)
    except Exception as exc:
        raise UpstreamChangedError("Movie page is not parseable HTML") from exc

    url_meta = doc.xpath("//meta[@property='og:url']/@content")
    slug_match = FILM_PATH_RE.search(url_meta[0]) if url_meta else None
    title_el = doc.xpath("//h1[contains(@class, 'primaryname')]//span[contains(@class, 'name')]")
    if not slug_match or not title_el:
        raise UpstreamChangedError("Movie page markup changed: title or url not found")
    slug = slug_match.group(1)

    year = None
    year_el = doc.xpath("//*[contains(@class, 'releasedate')]//a")
    if year_el and _text(year_el[0]).isdigit():
        year = int(_text(year_el[0]))

    directors = _directors(
        doc.xpath("//span[contains(@class, 'contributorlist')]//a[contains(@href, '/director/')]")
    )
    ident = doc.xpath("//meta[@name='production:identifier']/@content")
    letterboxd_id, short_id = _ids_from_identifier(ident[0] if ident else None)

    tmdb_id = tmdb_category = None
    link = doc.xpath("//a[@data-track-action='TMDB']/@href")
    if link:
        m = re.search(r"/(movie|tv)/(\d+)", link[0])
        if m:
            tmdb_category, tmdb_id = m.group(1), int(m.group(2))

    return Movie(
        slug=slug,
        title=_text(title_el[0]),
        year=year,
        directors=directors,
        url=movie_url(slug),
        letterboxd_id=letterboxd_id,
        tmdb_id=tmdb_id,
        tmdb_category=tmdb_category,
        short_id=short_id,
    )


def parse_search_results(html_text: str) -> list[Movie]:
    """Parse a search page into movies; an empty list means no movie matched."""
    try:
        doc = lxml_html.fromstring(html_text)
    except Exception as exc:
        raise UpstreamChangedError("Search page is not parseable HTML") from exc

    items = doc.xpath("//li[contains(@class, 'search-result') and contains(@class, '-production')]")
    if not items:
        if doc.xpath("//*[contains(@class, 'no-results')]") or doc.xpath(
            "//li[contains(@class, 'search-result')]"
        ):
            return []
        raise UpstreamChangedError("Search page markup changed: no results container found")

    movies = []
    for item in items:
        poster = item.xpath(".//div[@data-item-slug]")
        title_link = item.xpath(".//*[contains(@class, 'film-title-wrapper')]/a")
        if not poster or not title_link:
            raise UpstreamChangedError("Search page markup changed: result without slug or title")
        slug = poster[0].get("data-item-slug")
        year_el = title_link[0].xpath(".//small//a")
        year = int(_text(year_el[0])) if year_el and _text(year_el[0]).isdigit() else None
        title = " ".join((title_link[0].text or "").split())
        letterboxd_id, short_id = _ids_from_identifier(poster[0].get("data-postered-identifier"))
        directors = _directors(item.xpath(".//a[contains(@href, '/director/')]"))
        movies.append(
            Movie(
                slug=slug,
                title=title or slug,
                year=year,
                directors=directors,
                url=movie_url(slug),
                letterboxd_id=letterboxd_id,
                short_id=short_id,
            )
        )
    return movies


def parse_watchlist_page(html_text: str) -> tuple[list[Movie], bool]:
    """Parse one watchlist page into (movies, has_next_page)."""
    try:
        doc = lxml_html.fromstring(html_text)
    except Exception as exc:
        raise UpstreamChangedError("Watchlist page is not parseable HTML") from exc

    # only the watchlist grid (div.poster-grid > ul.grid > li.griditem): other pages
    # (movie pages) carry posters elsewhere
    posters = doc.xpath(
        "//div[contains(@class, 'poster-grid')]/ul[contains(@class, 'grid')]"
        "/li[contains(@class, 'griditem')]//*[@data-item-slug]"
    )
    if not posters and not doc.xpath(
        "//*[contains(@class, 'poster-grid') or contains(@class, 'empty')]"
    ):
        raise UpstreamChangedError("Watchlist page markup changed: no poster list found")

    movies = [_poster_movie(poster, "Watchlist") for poster in posters]
    return movies, _has_next(doc)


def parse_diary_page(html_text: str) -> tuple[list[DiaryEntry], bool]:
    """Parse one diary page into (entries, has_next_page)."""
    try:
        doc = lxml_html.fromstring(html_text)
    except Exception as exc:
        raise UpstreamChangedError("Diary page is not parseable HTML") from exc

    rows = doc.xpath("//tr[contains(@class, 'diary-entry-row')]")
    if not rows and not doc.xpath("//table[contains(@class, 'diary-table')]"):
        raise UpstreamChangedError("Diary page markup changed: no diary table found")

    entries = []
    for row in rows:
        poster = row.xpath(".//*[@data-item-slug]")
        if not poster:
            raise UpstreamChangedError("Diary page markup changed: row without a movie")
        movie = _poster_movie(poster[0], "Diary")
        entry_id = row.get("data-viewing-id", "")
        if not _ENTRY_ID_RE.fullmatch(entry_id):
            raise UpstreamChangedError("Diary page markup changed: entry without an id")
        day = row.xpath(".//td[contains(@class, 'col-daydate')]//a/@href")
        date_match = _DIARY_DATE_RE.search(day[0]) if day else None
        if not date_match:
            raise UpstreamChangedError("Diary page markup changed: entry without a date")
        watched_on = "-".join(date_match.groups())
        rating = None
        for cls in row.xpath(
            ".//td[contains(@class, 'col-rating')]//*[contains(@class, 'rated-')]/@class"
        ):
            rm = _RATED_RE.search(cls)
            if rm:
                rating = int(rm.group(1)) / HALF_STARS_PER_STAR
                break
        liked = bool(
            row.xpath(".//td[contains(@class, 'col-like')]//*[contains(@class, 'icon-liked')]")
        )
        rewatch_cells = row.xpath(".//td[contains(@class, 'col-rewatch')]")
        rewatch = bool(rewatch_cells) and "icon-status-off" not in rewatch_cells[0].get("class", "")
        entries.append(DiaryEntry(movie, watched_on, rating, liked, rewatch, entry_id))
    return entries, _has_next(doc)


def parse_sidebar_movie_id(html_text: str) -> str | None:
    """Letterboxd movie id (digits of a `film:<id>` uid) from the signed-in sidebar; None
    when the form is missing (which is how a logged-out session looks) or the uid is not
    a film's."""
    try:
        doc = lxml_html.fromstring(html_text)
    except Exception:
        return None
    # current markup: the rating input carries a JSON identifier {"uid": "film:51716", ...}
    uid = None
    for raw in doc.xpath("//*[@data-rateable-identifier]/@data-rateable-identifier"):
        try:
            value = json.loads(raw).get("uid")
        except (ValueError, AttributeError):
            continue
        if isinstance(value, str):
            uid = value
            break
    if uid is None:  # older markup
        legacy = doc.xpath("//*[@id='frm-sidebar-rating']/@data-rateable-uid")
        uid = legacy[0] if legacy else None
    match = _FILM_UID_RE.fullmatch(uid.strip()) if uid else None
    return match.group(1) if match else None


_LID_RE = re.compile(r"[A-Za-z0-9]+")


def parse_sidebar_movie_lid(html_text: str, movie_id: str) -> str | None:
    """Letterboxd LID of the movie `movie_id` (the short id the log-entry API calls
    `productionId`) from the sidebar's `data-rateable-identifier` JSON
    ({"lid": "2axi", "uid": "film:51716"}); None when that movie has none."""
    try:
        doc = lxml_html.fromstring(html_text)
    except Exception:
        return None
    for raw in doc.xpath("//*[@data-rateable-identifier]/@data-rateable-identifier"):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        uid, lid = data.get("uid"), data.get("lid")
        match = _FILM_UID_RE.fullmatch(uid.strip()) if isinstance(uid, str) else None
        if match is None or match.group(1) != movie_id:
            continue  # another movie: its LID would log the wrong one
        if isinstance(lid, str) and _LID_RE.fullmatch(lid):
            return lid
    return None


def validate_date(value: str) -> str:
    """Return `value` when it is a zero-padded YYYY-MM-DD date, else raise UsageError."""
    try:
        if not _ISO_DATE_RE.fullmatch(value):
            raise ValueError(value)
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise UsageError(f"Invalid date '{value}', expected YYYY-MM-DD", {"value": value}) from None
    return value


def validate_rating(value: float) -> float:
    """Return `value` when it is 0-5 in steps of 0.5, else raise UsageError."""
    if (
        not math.isfinite(value)
        or not 0 <= value <= MAX_RATING
        or not (HALF_STARS_PER_STAR * value).is_integer()
    ):
        raise UsageError(
            f"Invalid rating {value}, expected 0 to {MAX_RATING:g} in steps of 0.5",
            {"value": str(value)},  # nan/inf are not valid JSON numbers
        )
    return value


def to_half_stars(rating: float | None) -> int:
    """Rating in stars as the 0-10 half-star payload integer (None, unrated, is 0)."""
    return 0 if rating is None else int(HALF_STARS_PER_STAR * rating)
