import contextlib
import csv
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import FIXTURES, FakeResponse, FakeSession, load_fixture

from lbxd import cli, export, filelock
from lbxd.cli import main
from lbxd.letterboxd import LetterboxdClient
from lbxd.output import AuthError, BlockedError, LbxdError, UpstreamChangedError

ZIP_BYTES = (FIXTURES / "export_sample.zip").read_bytes()
LOGIN_URL = "https://letterboxd.com/user/login.do"
EXPORT_URL = "https://letterboxd.com/data/export"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)

SLUGS = {
    "https://boxd.it/2axi": "seven-samurai",
    "https://boxd.it/2b0k": "ran",
    "https://boxd.it/2bdk": "stalker",
    "https://boxd.it/2bfy": "yojimbo",
}


def zip_response(content=ZIP_BYTES):
    return FakeResponse(200, headers={"Content-Type": "application/zip"}, content=content)


def html_response():
    page = '<html><form action="/user/login.do"><input name="password"></form></html>'
    return FakeResponse(200, page, headers={"Content-Type": "text/html"})


def login_ok():
    return FakeResponse(200, load_fixture("login_success.json"))


def make_client(tmp_path, routes):
    session = FakeSession({("POST", LOGIN_URL): login_ok(), **routes})
    return LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path), session


def installed(tmp_path, when=NOW):
    return export.install_export(tmp_path, ZIP_BYTES, now=when)


# --- readers ---------------------------------------------------------------------


def test_readers_parse_all_files(tmp_path):
    installed(tmp_path)
    data = export.read_export(tmp_path, SLUGS.get)
    assert [w.slug for w in data.watched] == ["seven-samurai", "ran", "stalker"]
    assert data.watched[0].year == 1954
    assert {r.slug: r.rating for r in data.ratings} == {
        "seven-samurai": 5.0,
        "ran": 4.5,
        "stalker": 3.5,
    }
    assert [w.slug for w in data.watchlist] == ["yojimbo"]


def test_diary_keeps_both_dates_and_repeat_viewings(tmp_path):
    installed(tmp_path)
    diary = export.read_export(tmp_path, SLUGS.get).diary
    assert len(diary) == 4
    first = diary[0]
    assert (first.date, first.watched_date) == ("2024-01-06", "2024-01-05")
    assert all(d.date != d.watched_date for d in diary)
    repeats = [d for d in diary if d.slug == "seven-samurai"]
    assert len(repeats) == 2
    assert [d.rewatch for d in repeats] == [False, True]
    assert repeats[1].tags == ["rewatch", "favorite"]


def test_readers_without_resolver_leave_slug_empty(tmp_path):
    installed(tmp_path)
    data = export.read_export(tmp_path)
    assert all(w.slug is None for w in data.watched)
    assert data.watched[0].uri == "https://boxd.it/2axi"


def test_missing_files_read_as_empty(tmp_path):
    data = export.read_export(tmp_path)
    assert data.watched == [] and data.diary == []


def test_missing_columns_is_upstream_change(tmp_path):
    directory = export.export_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "watched.csv").write_text("Date,Title\n2024-01-01,X\n")
    with pytest.raises(UpstreamChangedError) as exc:
        export.read_export(tmp_path)
    assert exc.value.exit_code == 5


def test_unrated_rows_skipped_in_ratings(tmp_path):
    directory = export.export_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "ratings.csv").write_text(
        "Date,Name,Year,Letterboxd URI,Rating\n2024-01-01,A,2000,https://boxd.it/a,\n"
    )
    assert export.read_ratings(directory) == []


# --- install / freshness -----------------------------------------------------------


def test_install_extracts_csvs_and_meta(tmp_path):
    meta = installed(tmp_path)
    directory = export.export_dir(tmp_path)
    assert meta["files"] == ["diary.csv", "ratings.csv", "watched.csv", "watchlist.csv"]
    assert (directory / "watched.csv").is_file()
    assert export.read_meta(tmp_path)["stale"] is False
    assert sorted(p.name for p in tmp_path.iterdir()) == ["export", "export.lock", "export.started"]


def make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


HEADER = "Date,Name,Year,Letterboxd URI\n"


def test_install_skips_nested_traversal_and_non_csv(tmp_path):
    content = make_zip(
        {
            "watched.csv": HEADER,
            "../evil.csv": HEADER,
            "readme.txt": "x",
            "likes/films.csv": HEADER,
        }
    )
    meta = export.install_export(tmp_path, content)
    directory = export.export_dir(tmp_path)
    assert meta["files"] == ["watched.csv"]
    assert not (tmp_path.parent / "evil.csv").exists()
    assert not (directory / "readme.txt").exists() and not (directory / "films.csv").exists()


def test_nested_duplicate_name_does_not_overwrite_top_level(tmp_path):
    top = HEADER + "2024-01-01,Top,2000,https://boxd.it/t\n"
    nested = HEADER + "2020-01-01,Nested,1999,https://boxd.it/n\n"
    content = make_zip(
        {"watched.csv": top, "deleted/watched.csv": nested, "likes/watched.csv": nested}
    )
    export.install_export(tmp_path, content)
    assert [w.name for w in export.read_export(tmp_path).watched] == ["Top"]


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_duplicate_top_level_names_first_wins(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("watched.csv", HEADER + "2024-01-01,First,2000,u\n")
        z.writestr("watched.csv", HEADER + "2024-01-01,Second,2000,u\n")
    export.install_export(tmp_path, buf.getvalue())
    assert [w.name for w in export.read_export(tmp_path).watched] == ["First"]


def test_zip_without_csv_is_upstream_change(tmp_path):
    with pytest.raises(UpstreamChangedError):
        export.install_export(tmp_path, make_zip({"readme.txt": "x", "likes/films.csv": HEADER}))
    assert not export.export_dir(tmp_path).exists()


def test_oversized_export_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "MAX_UNCOMPRESSED", 10)
    with pytest.raises(UpstreamChangedError):
        export.install_export(tmp_path, make_zip({"watched.csv": HEADER}))


def test_failure_mid_extraction_cleans_up_and_keeps_previous(tmp_path, monkeypatch):
    installed(tmp_path)

    def boom(self, info):
        raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "read", boom)
    with pytest.raises(OSError):
        export.install_export(tmp_path, make_zip({"watched.csv": HEADER}))
    assert (export.export_dir(tmp_path) / "diary.csv").is_file()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["export", "export.lock", "export.started"]


def test_bom_prefixed_csv_is_read(tmp_path):
    directory = export.export_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "watched.csv").write_bytes(
        b"\xef\xbb\xbf" + (HEADER + "2024-01-01,A,2000,https://boxd.it/a\n").encode()
    )
    assert export.read_export(tmp_path).watched[0].name == "A"


def test_short_rows_and_garbage_values_do_not_crash(tmp_path):
    directory = export.export_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "watched.csv").write_text(HEADER + "2024-01-01,Short\n")
    (directory / "ratings.csv").write_text(
        "Date,Name,Year,Letterboxd URI,Rating\n2024-01-01,A,N/A,https://boxd.it/a,N/A\n"
        "2024-01-01,B,N/A,https://boxd.it/b,3.5\n"
    )
    data = export.read_export(tmp_path)
    assert data.watched[0].year is None and data.watched[0].uri == ""
    assert [(r.name, r.year, r.rating) for r in data.ratings] == [("B", None, 3.5)]


def test_read_export_resolves_each_uri_once(tmp_path):
    installed(tmp_path)
    seen: list[str] = []

    def resolver(uri):
        seen.append(uri)
        return SLUGS.get(uri)

    export.read_export(tmp_path, resolver)
    assert len(seen) == len(set(seen))


def test_read_meta_corrupt_or_non_dict(tmp_path):
    directory = export.export_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text("{not json")
    assert export.read_meta(tmp_path) is None
    (directory / "meta.json").write_text("[1, 2]")
    assert export.read_meta(tmp_path) is None


def test_mark_stale_with_corrupt_meta_writes_stale(tmp_path):
    directory = export.export_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text("garbage")
    export.mark_stale(tmp_path)
    assert export.read_meta(tmp_path) == {"stale": True}


def test_install_replaces_previous_export(tmp_path):
    installed(tmp_path)
    (export.export_dir(tmp_path) / "stray.csv").write_text("x")
    installed(tmp_path)
    assert not (export.export_dir(tmp_path) / "stray.csv").exists()


def test_failed_install_keeps_previous_export(tmp_path):
    installed(tmp_path)
    with pytest.raises(UpstreamChangedError):
        export.install_export(tmp_path, b"not a zip")
    assert (export.export_dir(tmp_path) / "watched.csv").is_file()


def _fail_renames(monkeypatch, *failing):
    """Make the given `os.replace` calls fail (1: set aside, 2: install, 3: restore)."""
    real, calls = export.os.replace, []

    def replace(src, dst):
        calls.append(src)
        if len(calls) in failing:
            raise OSError("rename failed")
        real(src, dst)

    monkeypatch.setattr(export.os, "replace", replace)


def test_failed_rename_restores_the_previous_export_under_the_lock(tmp_path, monkeypatch):
    installed(tmp_path)
    stamp = (tmp_path / "export.started").read_text()
    held, real = [], export._locked

    @contextlib.contextmanager
    def spy(*args, **kwargs):
        with real(*args, **kwargs):
            try:
                yield
            finally:
                held.append((export.export_dir(tmp_path) / "diary.csv").is_file())

    monkeypatch.setattr(export, "_locked", spy)
    _fail_renames(monkeypatch, 2)
    with pytest.raises(OSError):
        export.install_export(tmp_path, make_zip({"watched.csv": HEADER}))
    assert held == [True]
    assert (tmp_path / "export.started").read_text() == stamp
    assert sorted(p.name for p in tmp_path.iterdir()) == ["export", "export.lock", "export.started"]


def test_failed_restore_does_not_delete_the_previous_export(tmp_path, monkeypatch):
    installed(tmp_path)
    _fail_renames(monkeypatch, 2, 3)
    with pytest.raises(OSError):
        export.install_export(tmp_path, make_zip({"watched.csv": HEADER}))
    assert [p for p in tmp_path.glob("export.tmp-*.old") if (p / "diary.csv").is_file()]


def test_is_fresh_rules():
    assert export.is_fresh({"downloaded_at": NOW.isoformat()}, NOW + timedelta(hours=23))
    assert not export.is_fresh({"downloaded_at": NOW.isoformat()}, NOW + timedelta(hours=25))
    assert not export.is_fresh({"downloaded_at": NOW.isoformat(), "stale": True}, NOW)
    assert not export.is_fresh(None, NOW)
    assert not export.is_fresh({"downloaded_at": "garbage"}, NOW)


def test_ensure_export_downloads_once_while_fresh(tmp_path):
    calls = []

    def fetch():
        calls.append(1)
        return ZIP_BYTES

    first = export.ensure_export(tmp_path, fetch, now=NOW)
    second = export.ensure_export(tmp_path, fetch, now=NOW + timedelta(hours=1))
    assert len(calls) == 1
    assert first["cached"] is False and second["cached"] is True


def test_ensure_export_redownloads_when_old_stale_or_forced(tmp_path):
    calls = []

    def fetch():
        calls.append(1)
        return ZIP_BYTES

    export.ensure_export(tmp_path, fetch, now=NOW)
    export.ensure_export(tmp_path, fetch, now=NOW + timedelta(hours=25))
    assert len(calls) == 2
    export.mark_stale(tmp_path)
    export.ensure_export(tmp_path, fetch)
    assert len(calls) == 3
    export.ensure_export(tmp_path, fetch, force=True)
    assert len(calls) == 4


# --- client download ---------------------------------------------------------------


def test_download_export_returns_zip_bytes(tmp_path):
    client, session = make_client(tmp_path, {("GET", EXPORT_URL): zip_response()})
    assert client.download_export() == ZIP_BYTES
    assert session.count("POST", LOGIN_URL) == 1


def test_non_zip_response_is_upstream_changed_without_headers(tmp_path):
    bad = FakeResponse(
        200,
        "{}",
        headers={"Content-Type": "application/json", "Set-Cookie": "secret=abc123"},
    )
    client, _ = make_client(tmp_path, {("GET", EXPORT_URL): bad})
    with pytest.raises(UpstreamChangedError) as exc:
        client.download_export()
    assert exc.value.exit_code == 5
    assert exc.value.details == {"status_code": 200, "content_type": "application/json"}
    assert "abc123" not in json.dumps(exc.value.to_payload())


def test_html_response_triggers_one_relogin_then_succeeds(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(
        tmp_path, {("GET", EXPORT_URL): [html_response(), zip_response()]}
    )
    assert client.download_export() == ZIP_BYTES
    assert session.count("POST", LOGIN_URL) == 1


def test_html_after_relogin_is_auth_error(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(tmp_path, {("GET", EXPORT_URL): html_response()})
    with pytest.raises(AuthError):
        client.download_export()
    assert session.count("GET", EXPORT_URL) == 2


def test_blocked_export_is_exit_6(tmp_path):
    client, _ = make_client(tmp_path, {("GET", EXPORT_URL): FakeResponse(429)})
    with pytest.raises(BlockedError):
        client.download_export()


# --- CLI ---------------------------------------------------------------------------


def test_cli_export_prints_only_final_json(monkeypatch, tmp_path, capsys):
    client, _ = make_client(tmp_path, {("GET", EXPORT_URL): zip_response()})
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["export"])
    captured = capsys.readouterr()
    out = json.loads(captured.out)  # the whole of stdout is a single JSON document
    # the exact output fields (README.md)
    assert set(out) == {"status", "path", "downloaded_at", "cached", "stale", "files"}
    assert out["status"] == "ok" and out["cached"] is False
    assert out["path"] == str(Path(tmp_path) / "export")
    assert "watched.csv" in out["files"] and out["downloaded_at"]
    assert captured.err == ""


def test_cli_export_reuses_cache_unless_forced(monkeypatch, tmp_path, capsys):
    client, session = make_client(tmp_path, {("GET", EXPORT_URL): zip_response()})
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["export"])
    main(["export"])
    main(["export", "--force"])
    outs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [o["cached"] for o in outs] == [False, True, False]
    assert session.count("GET", EXPORT_URL) == 2


def test_cli_error_output_has_no_cookies(monkeypatch, tmp_path, capsys):
    bad = FakeResponse(
        200,
        "oops",
        headers={"Content-Type": "text/plain", "Set-Cookie": "session=topsecret"},
    )
    client, session = make_client(tmp_path, {("GET", EXPORT_URL): bad})
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    with pytest.raises(SystemExit) as exc:
        main(["export"])
    assert exc.value.code == 5
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)
    assert err["status"] == "error"
    for secret in ("topsecret", "set-cookie", "csrf-"):
        assert secret not in captured.err.lower()


def test_challenge_page_is_blocked_not_auth(tmp_path):
    challenge = FakeResponse(
        200, "<html>Just a moment...</html>", headers={"Content-Type": "text/html"}
    )
    client, session = make_client(tmp_path, {("GET", EXPORT_URL): challenge})
    with pytest.raises(BlockedError) as exc:
        client.download_export()
    assert exc.value.exit_code == 6
    assert session.count("POST", LOGIN_URL) == 1  # no re-login for a challenge


def test_download_started_before_a_write_is_installed_stale(tmp_path):
    installed(tmp_path)

    def fetch():
        export.mark_stale(tmp_path)  # an account write lands while the download runs
        return ZIP_BYTES

    status = export.ensure_export(tmp_path, fetch, force=True)
    assert status["stale"] is True
    assert not export.is_fresh(export.read_meta(tmp_path))


def test_download_started_after_a_write_is_fresh(tmp_path):
    installed(tmp_path)
    export.mark_stale(tmp_path)
    status = export.ensure_export(tmp_path, lambda: ZIP_BYTES)
    assert status["stale"] is False and status["cached"] is False
    assert export.is_fresh(export.read_meta(tmp_path))


def test_read_export_waits_for_an_install_in_progress(tmp_path):
    import threading

    installed(tmp_path)
    results = []
    with export._locked(tmp_path, exclusive=True):
        thread = threading.Thread(target=lambda: results.append(export.read_export(tmp_path)))
        thread.start()
        thread.join(0.2)
        assert thread.is_alive()  # blocked while the exclusive lock is held
    thread.join(5)
    assert len(results) == 1


def test_older_download_never_replaces_a_newer_export(tmp_path):
    first = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    second = datetime(2026, 1, 1, 10, 5, tzinfo=UTC)
    newer = make_zip({"watched.csv": HEADER + "2026-01-01,New,2020,https://boxd.it/aaa\n"})
    older = make_zip({"watched.csv": HEADER + "2026-01-01,Old,2020,https://boxd.it/bbb\n"})
    # the download that began at `second` lands first, the one from `first` after it
    export.install_export(tmp_path, newer, now=second, started=second)
    meta = export.install_export(tmp_path, older, now=second, started=first)
    names = [m.name for m in export.read_watched(export.export_dir(tmp_path))]
    assert names == ["New"]
    assert meta["downloaded_at"] == second.isoformat()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["export", "export.lock", "export.started"]


def test_stale_marker_alone_makes_the_export_stale(tmp_path, monkeypatch):
    installed(tmp_path, datetime.now(UTC))
    assert export.ensure_export(tmp_path, lambda: pytest.fail("fresh"))["cached"] is True
    real_replace = Path.replace

    def failing_replace(self, target):
        if self.name.startswith("meta.json"):
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    with pytest.raises(OSError):
        export.mark_stale(tmp_path)  # marker written, meta.json update failed
    monkeypatch.undo()
    assert export.read_meta(tmp_path).get("stale") is not True
    calls = []
    status = export.ensure_export(tmp_path, lambda: calls.append(1) or ZIP_BYTES)
    assert calls and status["cached"] is False


def test_non_finite_ratings_are_not_ratings(tmp_path):
    directory = tmp_path / "export"
    directory.mkdir()
    (directory / "ratings.csv").write_text(
        "Date,Name,Year,Letterboxd URI,Rating\n"
        "2024-01-01,A,2000,https://boxd.it/a,NaN\n"
        "2024-01-01,B,2000,https://boxd.it/b,inf\n"
        "2024-01-01,C,2000,https://boxd.it/c,-Infinity\n"
        "2024-01-01,D,2000,https://boxd.it/d,4.5\n"
    )
    assert [(r.name, r.rating) for r in export.read_ratings(directory)] == [("D", 4.5)]


def test_locking_is_never_silently_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(filelock, "fcntl", None)
    monkeypatch.setattr(filelock, "msvcrt", None)
    with pytest.raises(LbxdError), export._locked(tmp_path, exclusive=True):
        pytest.fail("lock should not be granted")


def test_windows_style_locking_is_used_without_fcntl(tmp_path, monkeypatch):
    calls = []

    class FakeMsvcrt:
        LK_NBLCK, LK_UNLCK = 2, 0

        @staticmethod
        def locking(fd, mode, nbytes):
            calls.append(mode)

    monkeypatch.setattr(filelock, "fcntl", None)
    monkeypatch.setattr(filelock, "msvcrt", FakeMsvcrt)
    installed(tmp_path)
    export.read_export(tmp_path)
    assert calls and calls[0] == 2 and calls[-1] == 0 and calls.count(2) == calls.count(0)


# --- watchlist_if_fresh ------------------------------------------------------------


def watchlist_zip(rows="2024-05-01,Yojimbo,1961,https://boxd.it/2bfy\n"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("watchlist.csv", "Date,Name,Year,Letterboxd URI\n" + rows)
    return buffer.getvalue()


def test_watchlist_if_fresh_reads_rows_and_reports_resolution(tmp_path):
    export.install_export(tmp_path, watchlist_zip(), now=NOW)
    found = export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW)
    assert [r.slug for r in found.rows] == ["yojimbo"]
    assert found.downloaded_at == NOW and found.resolved
    partial = export.watchlist_if_fresh(tmp_path, lambda _uri: None, now=NOW)
    assert partial.resolved is False


def test_watchlist_if_fresh_rejects_old_stale_flagged_and_missing(tmp_path):
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW) is None  # no export
    export.install_export(tmp_path, watchlist_zip(), now=NOW)
    later = NOW + timedelta(hours=25)
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=later) is None  # old
    export.mark_stale(tmp_path)
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW) is None  # stale meta
    export.install_export(tmp_path, watchlist_zip(), now=NOW)
    (tmp_path / export.STALE_MARKER).write_text(datetime.now(UTC).isoformat())
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW) is None  # flagged


def test_watchlist_if_fresh_without_csv_or_with_broken_csv(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("watched.csv", "Date,Name,Year,Letterboxd URI\n")
    export.install_export(tmp_path, buffer.getvalue(), now=NOW)
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW) is None
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("watchlist.csv", "wrong,header\n1,2\n")
    export.install_export(tmp_path, buffer.getvalue(), now=NOW)
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW) is None


def test_watchlist_if_fresh_survives_an_oversized_csv_field(tmp_path):
    big = "x" * (csv.field_size_limit() + 10)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("watchlist.csv", f"Date,Name,Year,Letterboxd URI\n2024-01-01,{big},1,u\n")
    export.install_export(tmp_path, buffer.getvalue(), now=NOW)
    assert export.watchlist_if_fresh(tmp_path, SLUGS.get, now=NOW) is None
