"""Typer app; each command is a thin wrapper that emits JSON."""

from __future__ import annotations

import math
import os
import sys
import traceback
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import typer
from curl_cffi.requests.exceptions import RequestException

from lbx import __version__, config, export
from lbx.export import ExportData
from lbx.letterboxd import LetterboxdClient, session
from lbx.letterboxd.pacing import Budget
from lbx.moviecache import MovieCache
from lbx.output import BlockedError, LbxError, Status, UsageError, emit, fail
from lbx.profile import DEFAULT_CANDIDATE_LIMIT, build_profile, recommend_candidates
from lbx.tmdb import TmdbClient

DEFAULT_SEARCH_LIMIT = 10
DEFAULT_LIST_LIMIT = 100

app = typer.Typer(
    add_completion=False, no_args_is_help=False, help="Agent-oriented Letterboxd CLI."
)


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
        help="Longest total wait for Letterboxd throttling, 0-3600 (default: LBX_MAX_WAIT or 60).",
    ),
) -> None:
    """lbx root command."""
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


def _page[T](items: Sequence[T], limit: int) -> tuple[list[T], bool]:
    """`items` was fetched with `limit + 1`: the first `limit` and whether more existed."""
    return list(items[:limit]), len(items) > limit


# The positional argument is named `target` in Python (it would shadow the `movie` command).
MOVIE_ARGUMENT = typer.Argument(..., metavar="MOVIE", help="Movie slug or Letterboxd URL.")


@app.command()
def movie(
    target: str = MOVIE_ARGUMENT,
    tmdb: bool = typer.Option(False, "--tmdb", help="Include the TMDB id."),
) -> None:
    """Show a movie."""
    found = make_client().get_movie(target)
    emit(Status.OK, {"movie": found.to_dict(include_tmdb=tmdb)})


@app.command()
def search(
    query: str = typer.Argument(..., help="Free-text movie title."),
    limit: int = typer.Option(
        DEFAULT_SEARCH_LIMIT, "--limit", min=1, help="Maximum number of results."
    ),
) -> None:
    """Search movies by title."""
    movies = make_client().search(query, limit)
    emit(Status.OK, {"movies": [m.to_dict() for m in movies]})


REFRESH_OPTION = typer.Option(
    False, "--refresh", help="Skip the 15-minute list cache and read from Letterboxd."
)

watchlist_app = typer.Typer(help="Manage the watchlist.", no_args_is_help=False)
app.add_typer(watchlist_app, name="watchlist")


@watchlist_app.command("list")
def watchlist_list(
    limit: int = typer.Option(
        DEFAULT_LIST_LIMIT, "--limit", min=1, help="Maximum number of movies."
    ),
    refresh: bool = REFRESH_OPTION,
) -> None:
    """List the watchlist (`truncated` is true when more movies exist)."""
    read = make_client(authenticated=True).watchlist_read(limit, refresh)
    movies, truncated = _page(read.items, limit)
    emit(
        Status.OK,
        {
            "movies": [m.to_dict() for m in movies],
            "truncated": truncated,
            "source": read.source,
            "as_of": read.as_of,
        },
    )


@watchlist_app.command("add")
def watchlist_add(target: str = MOVIE_ARGUMENT) -> None:
    """Add a movie to the watchlist."""
    found = make_client(authenticated=True).watchlist_add(target)
    emit(Status.ADDED, {"movie": found.to_dict()})


@watchlist_app.command("remove")
def watchlist_remove(target: str = MOVIE_ARGUMENT) -> None:
    """Remove a movie from the watchlist."""
    found = make_client(authenticated=True).watchlist_remove(target)
    emit(Status.REMOVED, {"movie": found.to_dict()})


diary_app = typer.Typer(help="Read and write the diary.", no_args_is_help=False)
app.add_typer(diary_app, name="diary")


@diary_app.command("list")
def diary_list(
    since: str | None = typer.Option(None, "--since", help="Only entries on/after YYYY-MM-DD."),
    limit: int = typer.Option(
        DEFAULT_LIST_LIMIT, "--limit", min=1, help="Maximum number of entries."
    ),
    refresh: bool = REFRESH_OPTION,
) -> None:
    """List diary entries, newest first (`truncated` is true when more exist)."""
    read = make_client(authenticated=True).diary_read(since, limit, refresh)
    entries, truncated = _page(read.items, limit)
    emit(
        Status.OK,
        {
            "entries": [e.to_dict() for e in entries],
            "truncated": truncated,
            "source": read.source,
            "as_of": read.as_of,
        },
    )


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
    emit(Status.LOGGED, entry.to_dict())


@app.command("export")
def export_command(
    force: bool = typer.Option(False, "--force", help="Download even if the cache is fresh."),
) -> None:
    """Download the account's data export (cached for 24 h)."""
    emit(Status.OK, dict(make_client(authenticated=True).ensure_export(force)))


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
    emit(Status.OK, digest)


@app.command("recommend-candidates")
def recommend_candidates_command(
    limit: int = typer.Option(
        DEFAULT_CANDIDATE_LIMIT, "--limit", min=1, help="Maximum number of candidates."
    ),
) -> None:
    """TMDB candidates based on your top-rated movies, minus everything already seen."""
    tmdb = make_tmdb()  # fail on a missing key before the long export work
    with _export_and_movies() as (data, movies):
        candidates = recommend_candidates(data, tmdb, movies, limit)
    emit(Status.OK, {"candidates": candidates})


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


def _cooldown_details() -> dict[str, int]:
    """`retry_after_seconds` while a shared throttle cooldown is active, else nothing."""
    try:
        left = session.default_pacer().cooldown_remaining()
    except Exception:  # best effort: a local state problem must not hide the real error
        return {}
    return {"retry_after_seconds": math.ceil(left)} if left > 0 else {}


def _error_for(exc: Exception) -> LbxError:
    """Map an unexpected exception to the error reported for it."""
    # Click usage errors (typer vendors click, so match structurally).
    format_message = getattr(exc, "format_message", None)
    if callable(format_message):
        return UsageError(format_message())
    # Raw exception text can carry URLs or credentials: report the type only
    # (LBX_DEBUG=1 prints the stack frames, without messages, on stderr ahead of the JSON line).
    if os.environ.get("LBX_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"):
        _print_frames(exc)
    if isinstance(exc, RequestException):
        return BlockedError(f"Network request failed ({type(exc).__name__})", _cooldown_details())
    return LbxError(f"Unexpected error ({type(exc).__name__})")


def main(argv: list[str] | None = None, cli: typer.Typer = app) -> None:
    """Entry point: run the CLI; every failure becomes one JSON error on stderr."""
    try:
        code = cli(args=argv, standalone_mode=False)
        if isinstance(code, int) and code:
            raise SystemExit(code)
    except LbxError as err:
        fail(err)
    except typer.Exit as exc:
        raise SystemExit(exc.exit_code) from None
    except typer.Abort:
        fail(UsageError("aborted"))
    except Exception as exc:
        fail(_error_for(exc))
