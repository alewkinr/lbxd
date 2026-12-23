"""Typer app; each command is a thin wrapper that emits JSON."""

from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import typer
from curl_cffi.requests.exceptions import RequestException

from lbxd import __version__, config, export
from lbxd.export import ExportData
from lbxd.exportread import watchlist_offline
from lbxd.letterboxd import LetterboxdClient, cooldown_details
from lbxd.letterboxd.pacing import Budget
from lbxd.moviecache import MovieCache
from lbxd.output import BlockedError, LbxdError, UsageError, emit, fail
from lbxd.paging import PageRequest
from lbxd.profile import DEFAULT_CANDIDATE_PAGE_SIZE, build_profile, recommend_candidates
from lbxd.tmdb import TmdbClient

DEFAULT_SEARCH_PAGE_SIZE = 10
DEFAULT_LIST_PAGE_SIZE = 100

app = typer.Typer(no_args_is_help=False, help="Agent-oriented Letterboxd CLI.")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


_budget: Budget | None = None  # one per invocation, shared by every client it builds


@app.callback()
def root(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show version."
    ),
    max_wait: str | None = typer.Option(
        None,
        "--max-wait",
        metavar="SECONDS",
        help="Longest total wait for Letterboxd throttling, 0-3600 (default: LBXD_MAX_WAIT or 60).",
    ),
) -> None:
    """lbxd root command."""
    global _budget
    seconds = (
        config.validate_max_wait(max_wait, "--max-wait")
        if max_wait is not None
        else config.max_wait()
    )
    _budget = Budget(seconds)


def _shared_budget() -> Budget:
    global _budget
    if _budget is None:  # the root callback did not run (library use)
        _budget = Budget(config.max_wait())
    return _budget


def make_client(*, authenticated: bool = False) -> LetterboxdClient:
    """Build the Letterboxd client (patched in tests)."""
    budget = _shared_budget()
    if authenticated:
        username, password = config.get_credentials()
        return LetterboxdClient(username, password, budget=budget)
    return LetterboxdClient(budget=budget)


# The positional argument is named `target` in Python (it would shadow the `movie` command).
MOVIE_ARGUMENT = typer.Argument(..., metavar="MOVIE", help="Movie slug or Letterboxd URL.")


def _page_size_option(default: int, note: str = "") -> Any:
    text = f"Maximum number of items returned.{note}"
    return typer.Option(default, "--page-size", min=1, help=text)


LARGE_READ_NOTE = " Large values take longer: about 30 seconds more for 1000."


PAGE_TOKEN_OPTION = typer.Option(
    "", "--page-token", help="`next_page_token` of the previous page (default: first page)."
)


@app.command()
def movie(
    target: str = MOVIE_ARGUMENT,
    tmdb: bool = typer.Option(False, "--tmdb", help="Include the TMDB id."),
) -> None:
    """Show a movie."""
    found = make_client().get_movie(target)
    emit({"movie": found.to_dict(include_tmdb=tmdb)})


@app.command()
def search(
    query: str = typer.Argument(..., help="Free-text movie title."),
    page_size: int = _page_size_option(DEFAULT_SEARCH_PAGE_SIZE),
    page_token: str = PAGE_TOKEN_OPTION,
) -> None:
    """Search movies by title."""
    page = PageRequest.parse(page_size, page_token, "search", query.strip())
    found = make_client().search(query)
    movies, token = page.cut(found, lambda m: m.slug, complete=True)
    emit({"movies": [m.to_dict() for m in movies], "next_page_token": token})


REFRESH_OPTION = typer.Option(
    False, "--refresh", help="Skip the 15-minute list cache and read from Letterboxd."
)

watchlist_app = typer.Typer(help="Manage the watchlist.", no_args_is_help=False)
app.add_typer(watchlist_app, name="watchlist")


@watchlist_app.command("list")
def watchlist_list(
    page_size: int = _page_size_option(DEFAULT_LIST_PAGE_SIZE, LARGE_READ_NOTE),
    page_token: str = PAGE_TOKEN_OPTION,
    refresh: bool = REFRESH_OPTION,
) -> None:
    """List the watchlist."""
    page = PageRequest.parse(page_size, page_token, "watchlist")
    client = make_client(authenticated=True)
    found = client.watchlist_read(page.end, refresh, watchlist_offline(client))
    movies, token = page.cut(found, lambda m: m.slug)
    emit({"movies": [m.to_dict() for m in movies], "next_page_token": token})


@watchlist_app.command("add")
def watchlist_add(target: str = MOVIE_ARGUMENT) -> None:
    """Add a movie to the watchlist."""
    found = make_client(authenticated=True).watchlist_add(target)
    emit({"movie": found.to_dict()})


@watchlist_app.command("remove")
def watchlist_remove(target: str = MOVIE_ARGUMENT) -> None:
    """Remove a movie from the watchlist."""
    found = make_client(authenticated=True).watchlist_remove(target)
    emit({"movie": found.to_dict()})


diary_app = typer.Typer(help="Read and write the diary.", no_args_is_help=False)
app.add_typer(diary_app, name="diary")


@diary_app.command("list")
def diary_list(
    since: str | None = typer.Option(None, "--since", help="Only entries on/after YYYY-MM-DD."),
    page_size: int = _page_size_option(DEFAULT_LIST_PAGE_SIZE, LARGE_READ_NOTE),
    page_token: str = PAGE_TOKEN_OPTION,
    refresh: bool = REFRESH_OPTION,
) -> None:
    """List diary entries, newest first."""
    page = PageRequest.parse(page_size, page_token, "diary", since)
    found = make_client(authenticated=True).diary_read(since, page.end, refresh)
    entries, token = page.cut(found, lambda e: (e.movie.slug, e.watched_on))
    emit({"entries": [e.to_dict() for e in entries], "next_page_token": token})


@diary_app.command("add")
def diary_add(
    target: str = MOVIE_ARGUMENT,
    date: str | None = typer.Option(None, "--date", help="Watched on YYYY-MM-DD (default: today)."),
    rating: float | None = typer.Option(None, "--rating", help="0 to 5 in steps of 0.5."),
    liked: bool = typer.Option(False, "--liked", help="Mark the movie as liked."),
    rewatch: bool = typer.Option(False, "--rewatch", help="Mark as a rewatch."),
) -> None:
    """Log a movie in the diary."""
    entry = make_client(authenticated=True).diary_add(target, date, rating, liked, rewatch)
    emit(entry.to_dict())


@app.command("export")
def export_command(
    force: bool = typer.Option(False, "--force", help="Download even if the cache is fresh."),
) -> None:
    """Download the account's data export (cached for 24 h)."""
    emit(dict(make_client(authenticated=True).ensure_export(force)))


def make_movie_cache(client: LetterboxdClient) -> MovieCache:
    """Build the movie cache over the client (patched in tests)."""
    return MovieCache(client, account_dir=client.account_path)


def make_tmdb() -> TmdbClient:
    """Build the TMDB client; fails with exit 3 when TMDB_API_KEY is missing."""
    return TmdbClient()  # reads TMDB_API_KEY


@contextmanager
def _export_and_movies() -> Iterator[tuple[ExportData, MovieCache]]:
    """A fresh export read with slugs resolved, plus the movie cache (closed on exit)."""
    client = make_client(authenticated=True)
    movies = make_movie_cache(client)
    try:
        status = client.ensure_export()
        if status.get("stale"):
            # an account write landed while the download was in flight: fetch once more
            status = client.ensure_export(force=True)
            if status.get("stale"):
                raise BlockedError(
                    "The account kept changing while its export downloaded; try again shortly"
                )
        yield export.read_export(client.account_path, movies.slug_for_uri), movies
    finally:
        movies.close()


@app.command()
def profile() -> None:
    """Taste digest from the account's export (first run can take minutes)."""
    with _export_and_movies() as (data, movies):
        digest = build_profile(data, movies)
    emit(digest)


@app.command("recommend-candidates")
def recommend_candidates_command(
    page_size: int = _page_size_option(DEFAULT_CANDIDATE_PAGE_SIZE),
    page_token: str = PAGE_TOKEN_OPTION,
) -> None:
    """TMDB candidates based on your top-rated movies, minus everything already seen."""
    page = PageRequest.parse(page_size, page_token, "recommend-candidates")
    tmdb = make_tmdb()  # fail on a missing key before the long export work
    with _export_and_movies() as (data, movies):
        candidates, token = recommend_candidates(data, tmdb, movies, page)
    emit({"candidates": candidates, "next_page_token": token})


def _print_frames(exc: BaseException) -> None:
    """Debug aid: the stack frames of `exc` and its causes. Exception messages are left
    out, as they can embed URLs, API keys or credentials."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        print("Traceback (most recent call last):", file=sys.stderr)
        traceback.print_tb(current.__traceback__, file=sys.stderr)
        print(f"{type(current).__name__}: <message withheld>", file=sys.stderr)
        current = current.__cause__ or current.__context__


def _error_for(exc: Exception) -> LbxdError:
    """Map an unexpected exception to the error reported for it."""
    # Click usage errors (typer vendors click, so match structurally).
    format_message = getattr(exc, "format_message", None)
    if callable(format_message):
        return UsageError(format_message())
    # Raw exception text can carry URLs or credentials: report the type only
    # (LBXD_DEBUG=1 prints the stack frames, without messages, on stderr ahead of the JSON line).
    if os.environ.get("LBXD_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"):
        _print_frames(exc)
    if isinstance(exc, RequestException):
        return BlockedError(f"Network request failed ({type(exc).__name__})", cooldown_details())
    return LbxdError(f"Unexpected error ({type(exc).__name__})")


def main(argv: list[str] | None = None, cli: typer.Typer = app) -> None:
    """Entry point: run the CLI; every failure becomes one JSON error on stderr."""
    try:
        code = cli(args=argv, standalone_mode=False)
        if isinstance(code, int) and code:
            raise SystemExit(code)
    except LbxdError as err:
        fail(err)
    except typer.Exit as exc:
        raise SystemExit(exc.exit_code) from None
    except typer.Abort:
        fail(UsageError("aborted"))
    except Exception as exc:
        fail(_error_for(exc))
