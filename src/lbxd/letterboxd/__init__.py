"""Letterboxd access: the only package that knows Letterboxd URLs and HTML.

`urls` builds and reads URLs, `parsers` turns pages into models, `session` owns login and
HTTP classification, `client` is the movie/watchlist/diary/export API on top of them.
"""

from lbxd.letterboxd.client import LetterboxdClient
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
from lbxd.letterboxd.session import check_json_result, cooldown_details
from lbxd.letterboxd.urls import LOGIN_URL, movie_url, short_id_from_uri, short_url, slug_from_url

__all__ = [
    "LOGIN_URL",
    "LetterboxdClient",
    "check_json_result",
    "cooldown_details",
    "movie_url",
    "parse_diary_page",
    "parse_movie_page",
    "parse_search_results",
    "parse_sidebar_movie_id",
    "parse_sidebar_movie_lid",
    "parse_watchlist_page",
    "short_id_from_uri",
    "short_url",
    "slug_from_url",
    "validate_date",
    "validate_rating",
]
