"""Letterboxd data export: download, cache freshness and typed CSV readers.

The download itself is ported from the original letterboxd_stats tool
(MIT, (c) 2024 mBaratta96); see LICENCE.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import os
import shutil
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TypedDict

from lbxd import filelock
from lbxd.output import LbxdError, UpstreamChangedError

META_NAME = "meta.json"
LOCK_NAME = "export.lock"
STALE_MARKER = "export.stale"
STARTED_NAME = "export.started"  # when the installed export's download began
MAX_AGE = timedelta(hours=24)
MAX_UNCOMPRESSED = 256 * 1024 * 1024  # cap on the extracted CSV bytes (zip-bomb guard)


class ExportMeta(TypedDict, total=False):
    """`meta.json` of the cached export."""

    downloaded_at: str  # ISO timestamp
    stale: bool
    files: list[str]


class ExportStatus(ExportMeta):
    """What `lbxd export` reports: the meta, where the export lives and whether it was reused."""

    path: str
    cached: bool


# Maps a boxd.it URI to a Letterboxd slug (None when it cannot be resolved).
Resolver = Callable[[str], str | None]


def export_dir(account_dir: Path) -> Path:
    return account_dir / "export"


@contextlib.contextmanager
def _locked(account_dir: Path, *, exclusive: bool) -> Iterator[None]:
    """Advisory lock on the account's export: readers share it, the directory swap and
    stale flagging take it exclusively, so a reader never sees a half-replaced export.
    (flock on POSIX, msvcrt byte locks on Windows; never silently skipped.)"""
    if not exclusive and not account_dir.is_dir():
        yield  # nothing to protect: no export was ever installed
        return
    with filelock.locked(account_dir / LOCK_NAME, exclusive=exclusive):
        yield


def _read_stamp(path: Path) -> datetime | None:
    """An ISO timestamp file's time (UTC when it is naive); None when absent or invalid."""
    try:
        stamp = datetime.fromisoformat(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _stale_since(account_dir: Path, started: datetime) -> bool:
    """True when a stale flag was raised at or after `started` (an account write that
    happened while a download was in flight)."""
    flagged = _read_stamp(account_dir / STALE_MARKER)
    return flagged is not None and flagged >= started


def _flagged_stale(account_dir: Path, meta: ExportMeta) -> bool:
    """True when the account was written to after the installed export's download began
    (the marker outlives a failed update of `meta.json`)."""
    flagged = _read_stamp(account_dir / STALE_MARKER)
    if flagged is None:
        return False
    began = _read_stamp(account_dir / STARTED_NAME)
    if began is None:
        try:
            began = datetime.fromisoformat(str(meta["downloaded_at"]))
        except (KeyError, ValueError):
            return True
        began = began if began.tzinfo else began.replace(tzinfo=UTC)
    return flagged >= began


# --- cache metadata ------------------------------------------------------------


def read_meta(account_dir: Path) -> ExportMeta | None:
    """Return the cached export's meta.json, or None when there is no usable export."""
    try:
        meta = json.loads((export_dir(account_dir) / META_NAME).read_text())
    except (OSError, ValueError):
        return None
    return ExportMeta(**meta) if isinstance(meta, dict) else None


def mark_stale(account_dir: Path) -> None:
    """Flag the account's cached export as stale so the next use re-downloads it.

    Also leaves a timestamp marker, so a download already in flight (which would
    otherwise install a fresh-looking meta) is recognised as outdated when it lands.
    Does nothing when no export has been downloaded yet and the account has no cache.
    """
    directory = export_dir(account_dir)
    if not account_dir.is_dir():
        return
    with _locked(account_dir, exclusive=True):
        marker = account_dir / STALE_MARKER
        marker.write_text(datetime.now(UTC).isoformat())
        if not directory.is_dir():
            return
        meta = read_meta(account_dir) or ExportMeta()
        meta["stale"] = True
        meta_path = directory / META_NAME
        tmp = meta_path.with_name(f"{META_NAME}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(meta))
        tmp.replace(meta_path)


def is_fresh(meta: ExportMeta | None, now: datetime | None = None) -> bool:
    """True when the export is not stale and was downloaded less than 24 h ago."""
    if not meta or meta.get("stale"):
        return False
    try:
        downloaded = datetime.fromisoformat(str(meta["downloaded_at"]))
    except (KeyError, ValueError):
        return False
    if downloaded.tzinfo is None:
        downloaded = downloaded.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - downloaded < MAX_AGE


# --- download ------------------------------------------------------------------


def _csv_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Top-level CSV members by file name. Subfolders (deleted/, likes/, lists/,
    orphaned/) hold same-named files that must not shadow the top-level ones."""
    members: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        parts = PurePosixPath(info.filename.replace("\\", "/")).parts
        if info.is_dir() or len(parts) != 1 or not parts[0].lower().endswith(".csv"):
            continue
        members.setdefault(parts[0], info)
    return members


def install_export(
    account_dir: Path,
    content: bytes,
    now: datetime | None = None,
    *,
    started: datetime | None = None,
) -> ExportMeta:
    """Extract the export zip's top-level CSVs into `<account>/export/`, replacing any
    previous export; a failed extraction keeps the previous one.

    `started` is when the download began: if the account was written to since, the
    installed export is flagged stale straight away."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        raise UpstreamChangedError("Export download is not a valid zip archive") from None
    with archive:
        members = _csv_members(archive)
        if not members:
            raise UpstreamChangedError("Export archive contains no CSV files")
        if sum(info.file_size for info in members.values()) > MAX_UNCOMPRESSED:
            raise UpstreamChangedError("Export archive is unreasonably large")
        account_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = export_dir(account_dir)
        tmp = Path(tempfile.mkdtemp(prefix="export.tmp-", dir=account_dir))
        old = tmp.with_name(tmp.name + ".old")
        meta = ExportMeta(
            downloaded_at=(now or datetime.now(UTC)).isoformat(),
            stale=False,
            files=sorted(members),
        )
        try:
            for name, info in members.items():
                (tmp / name).write_bytes(archive.read(info))
            with _locked(account_dir, exclusive=True):
                began = started or now or datetime.now(UTC)
                installed = _read_stamp(account_dir / STARTED_NAME)
                newer = read_meta(account_dir) if installed and installed > began else None
                if newer is not None:
                    # a download that began later already landed (a concurrent forced
                    # export): keep it rather than replace it with older data
                    shutil.rmtree(tmp, ignore_errors=True)
                    return newer
                if started is not None and _stale_since(account_dir, started):
                    meta["stale"] = True
                (tmp / META_NAME).write_text(json.dumps(meta))
                if target.exists():
                    os.replace(target, old)
                try:
                    os.replace(tmp, target)
                except BaseException:
                    if old.exists():  # still under the lock: readers never miss the export
                        os.replace(old, target)
                    raise
                # last: the stamp of a failed install would outrank other downloads
                (account_dir / STARTED_NAME).write_text(began.isoformat())
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        finally:
            if target.exists():  # else the restore failed too, and `old` is the only copy
                shutil.rmtree(old, ignore_errors=True)
    return meta


def ensure_export(
    account_dir: Path,
    fetch: Callable[[], bytes],
    *,
    force: bool = False,
    now: datetime | None = None,
) -> ExportStatus:
    """Return the export's meta (with `path` and `cached`), downloading when needed.

    `fetch` returns the zip bytes; it is only called when the export is missing,
    older than 24 h, marked stale, or `force` is set.
    """
    meta = read_meta(account_dir)
    if (
        not force
        and meta is not None
        and is_fresh(meta, now)
        and not _flagged_stale(account_dir, meta)
    ):
        cached = True
    else:
        cached = False
        started = datetime.now(UTC)  # an account write after this makes the download stale
        meta = install_export(account_dir, fetch(), now, started=started)
    return ExportStatus(**meta, path=str(export_dir(account_dir)), cached=cached)


# --- typed readers -------------------------------------------------------------


@dataclass(kw_only=True)
class ExportMovie:
    """A watched or watchlist row (the columns every export file shares)."""

    date: str
    name: str
    year: int | None
    uri: str
    slug: str | None = None


@dataclass(kw_only=True)
class RatedMovie(ExportMovie):
    rating: float


@dataclass(kw_only=True)
class DiaryRecord(ExportMovie):
    """One viewing; `date` is when it was logged, `watched_date` when it was watched."""

    rating: float | None
    rewatch: bool
    tags: list[str]
    watched_date: str


@dataclass
class ExportData:
    watched: list[ExportMovie] = field(default_factory=list)
    ratings: list[RatedMovie] = field(default_factory=list)
    diary: list[DiaryRecord] = field(default_factory=list)
    watchlist: list[ExportMovie] = field(default_factory=list)


def _rows(path: Path, required: tuple[str, ...]) -> Iterator[dict[str, str]]:
    if not path.is_file():
        return
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in required if c not in (reader.fieldnames or [])]
        if missing:
            raise UpstreamChangedError(
                f"Export file {path.name} is missing columns", {"columns": missing}
            )
        for row in reader:
            # short rows yield None values: read them as empty strings
            yield {k: (v or "") for k, v in row.items() if k is not None}


def _year_from_column(value: str) -> int | None:
    return int(value) if value.strip().isdigit() else None


def _rating(value: str) -> float | None:
    """The rating, or None when blank, unparseable or not finite (NaN/inf are not JSON)."""
    try:
        rating = float(value) if value.strip() else None
    except ValueError:
        return None
    return rating if rating is None or math.isfinite(rating) else None


def _slug(uri: str, resolver: Resolver | None) -> str | None:
    return resolver(uri) if resolver and uri else None


_BASE = ("Date", "Name", "Year", "Letterboxd URI")


def _read_movies(path: Path, resolver: Resolver | None) -> list[ExportMovie]:
    return [
        ExportMovie(
            date=r["Date"],
            name=r["Name"],
            year=_year_from_column(r["Year"]),
            uri=r["Letterboxd URI"],
            slug=_slug(r["Letterboxd URI"], resolver),
        )
        for r in _rows(path, _BASE)
    ]


def read_watched(directory: Path, resolver: Resolver | None = None) -> list[ExportMovie]:
    return _read_movies(directory / "watched.csv", resolver)


def read_watchlist(directory: Path, resolver: Resolver | None = None) -> list[ExportMovie]:
    return _read_movies(directory / "watchlist.csv", resolver)


@dataclass
class WatchlistExport:
    """The cached export's watchlist: rows, when the export was downloaded, and whether
    every row's short link resolved to a slug."""

    rows: list[ExportMovie]
    downloaded_at: datetime
    resolved: bool


def watchlist_if_fresh(
    account_dir: Path, resolver: Resolver, now: datetime | None = None
) -> WatchlistExport | None:
    """The export's watchlist when the export is fresh (not old, not stale or flagged) and has
    a `watchlist.csv`; None otherwise. Read under the shared export lock, never downloads."""
    try:
        with _locked(account_dir, exclusive=False):
            meta = read_meta(account_dir)
            if meta is None or not is_fresh(meta, now) or _flagged_stale(account_dir, meta):
                return None
            directory = export_dir(account_dir)
            if not (directory / "watchlist.csv").is_file():
                return None
            rows = read_watchlist(directory, resolver)
            downloaded = datetime.fromisoformat(str(meta["downloaded_at"]))
    except (OSError, ValueError, KeyError, csv.Error, LbxdError):
        return None  # optional shortcut: any trouble reading it falls back to the live read
    if downloaded.tzinfo is None:
        downloaded = downloaded.replace(tzinfo=UTC)
    return WatchlistExport(rows, downloaded, all(r.slug for r in rows))


def read_ratings(directory: Path, resolver: Resolver | None = None) -> list[RatedMovie]:
    ratings = []
    for r in _rows(directory / "ratings.csv", (*_BASE, "Rating")):
        rating = _rating(r["Rating"])
        if rating is None:
            continue
        ratings.append(
            RatedMovie(
                date=r["Date"],
                name=r["Name"],
                year=_year_from_column(r["Year"]),
                uri=r["Letterboxd URI"],
                rating=rating,
                slug=_slug(r["Letterboxd URI"], resolver),
            )
        )
    return ratings


def read_diary(directory: Path, resolver: Resolver | None = None) -> list[DiaryRecord]:
    required = (*_BASE, "Rating", "Rewatch", "Tags", "Watched Date")
    return [
        DiaryRecord(
            date=r["Date"],
            name=r["Name"],
            year=_year_from_column(r["Year"]),
            uri=r["Letterboxd URI"],
            rating=_rating(r["Rating"]),
            rewatch=r["Rewatch"].strip().lower() == "yes",
            tags=[t.strip() for t in r["Tags"].split(",") if t.strip()],
            watched_date=r["Watched Date"],
            slug=_slug(r["Letterboxd URI"], resolver),
        )
        for r in _rows(directory / "diary.csv", required)
    ]


def read_export(account_dir: Path, resolver: Resolver | None = None) -> ExportData:
    """Read all four CSVs of the account's cached export (missing files read as empty).

    The files are read under a shared lock so they always come from one export;
    slugs are resolved afterwards (resolving may take network round trips), each
    distinct URI once, even when it appears in several files.
    """
    directory = export_dir(account_dir)
    with _locked(account_dir, exclusive=False):
        data = ExportData(
            watched=read_watched(directory),
            ratings=read_ratings(directory),
            diary=read_diary(directory),
            watchlist=read_watchlist(directory),
        )
    if resolver is not None:
        resolved: dict[str, str | None] = {}
        for rows in (data.watched, data.ratings, data.diary, data.watchlist):
            for row in rows:
                if row.uri and row.uri not in resolved:
                    resolved[row.uri] = resolver(row.uri)
                row.slug = resolved.get(row.uri)
    return data
