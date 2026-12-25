"""Pins the output contract of README.md. A failure here means a change that
callers can see: update the document, CHANGELOG.md and skills/SKILL.md along with the test.
The fields of `profile` and `recommend-candidates` are pinned in test_profile.py, those of
`export` in test_export.py."""

import re
from pathlib import Path

import typer

from lbxd.cli import app
from lbxd.models import DiaryEntry, Movie
from lbxd.output import LbxdError, Status

DOCUMENT = (Path(__file__).parents[1] / "README.md").read_text()

COMMANDS = {
    "search": {"query", "--page-size", "--page-token"},
    "movie": {"target", "--tmdb"},
    "watchlist list": {"--page-size", "--page-token", "--refresh"},
    "watchlist add": {"target"},
    "watchlist remove": {"target"},
    "diary list": {"--since", "--page-size", "--page-token", "--refresh"},
    "diary add": {"target", "--date", "--rating", "--liked", "--rewatch"},
    "export": {"--force"},
    "profile": set(),
    "recommend-candidates": {"--page-size", "--page-token"},
}
EXIT_CODES = {
    "unexpected": 1,
    "unknown_outcome": 1,
    "usage": 2,
    "auth": 3,
    "not_found": 4,
    "upstream_changed": 5,
    "blocked": 6,
    "rejected": 7,
}
MOVIE_FIELDS = {"slug", "title", "year", "directors", "url", "letterboxd_id"}


def _parameters(command) -> set[str]:
    return {
        option for parameter in command.params for option in parameter.opts if option != "--help"
    }


def _commands(group, prefix="") -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for name, command in group.commands.items():
        if hasattr(command, "commands"):
            found.update(_commands(command, f"{prefix}{name} "))
        else:
            found[prefix + name] = _parameters(command)
    return found


def test_commands_and_options():
    root = typer.main.get_command(app)
    assert _commands(root) == COMMANDS
    assert _parameters(root) == {
        "--version",
        "--max-wait",
        "--install-completion",
        "--show-completion",
    }


def test_list_commands_say_that_a_large_read_takes_longer():
    root = typer.main.get_command(app)
    for name in ("watchlist", "diary"):
        options = {p.name: p for p in root.commands[name].commands["list"].params}
        assert "take longer" in options["page_size"].help


def test_statuses_and_exit_codes():
    assert {s.value for s in Status} == {"ok", "error"}
    errors = [LbxdError, *LbxdError.__subclasses__()]
    assert {e.code: e.exit_code for e in errors} == EXIT_CODES


def test_record_fields():
    movie = Movie(slug="ran", title="Ran", tmdb_id=11645)
    assert set(movie.to_dict()) == MOVIE_FIELDS
    assert set(movie.to_dict(include_tmdb=True)) == MOVIE_FIELDS | {"tmdb_id"}
    entry = DiaryEntry(movie, entry_id="7").to_dict()  # the id stays internal
    assert set(entry) == {"movie", "watched_on", "rating", "liked", "rewatch"}
    assert set(entry["movie"]) == MOVIE_FIELDS


def test_the_document_names_every_command_option_and_error():
    rows = {
        match.group(1): row
        for row in DOCUMENT.splitlines()
        if (match := re.match(r"\| `lbxd ([a-z-]+(?: (?:list|add|remove))?)[ `]", row))
    }
    for name, parameters in COMMANDS.items():
        for option in parameters:
            if option.startswith("--"):
                assert f"[{option}" in rows[name], (name, option)
        assert name in rows
    for code, exit_code in EXIT_CODES.items():
        assert f"| {exit_code} | `{code}` |" in DOCUMENT
