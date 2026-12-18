"""CLI wiring that other test files bypass: real factories, env errors, main() branches."""

import json

import pytest
import typer
from conftest import FakeResponse, FakeSession, load_fixture

from lbx import cli, config
from lbx.cli import main
from lbx.letterboxd import LetterboxdClient
from lbx.moviecache import MovieCache
from lbx.tmdb import TmdbClient

ENV_VARS = (config.USERNAME_VAR, config.PASSWORD_VAR, config.TMDB_KEY_VAR)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "cache_dir", lambda: tmp_path / "cache")
    return tmp_path


def run(args, capsys):
    with pytest.raises(SystemExit) as exc:
        main(args)
    captured = capsys.readouterr()
    return exc.value.code, captured.out, captured.err


@pytest.mark.parametrize(
    "args",
    [
        ["watchlist", "list"],
        ["watchlist", "add", "seven-samurai"],
        ["diary", "list"],
        ["diary", "add", "seven-samurai"],
        ["export"],
        ["profile"],
        ["recommend-candidates"],
    ],
)
def test_missing_credentials_exit_3(args, clean_env, monkeypatch, capsys):
    monkeypatch.setenv(config.TMDB_KEY_VAR, "key")
    code, out, err = run(args, capsys)
    assert code == 3
    assert out == ""
    payload = json.loads(err)
    assert payload["status"] == "error" and payload["error"]["code"] == "auth"
    assert payload["error"]["details"]["variable"] == config.USERNAME_VAR


def test_recommend_without_tmdb_key_fails_before_any_export_work(clean_env, monkeypatch, capsys):
    monkeypatch.setenv(config.USERNAME_VAR, "alice")
    monkeypatch.setenv(config.PASSWORD_VAR, "pw")
    monkeypatch.setattr(
        cli, "make_client", lambda **_kw: pytest.fail("export work started without a TMDB key")
    )
    code, out, err = run(["recommend-candidates"], capsys)
    assert code == 3 and out == ""
    assert json.loads(err)["error"]["details"]["variable"] == config.TMDB_KEY_VAR


def test_real_factories_build_clients(clean_env, monkeypatch):
    monkeypatch.setenv(config.USERNAME_VAR, "Alice")
    monkeypatch.setenv(config.PASSWORD_VAR, "pw")
    monkeypatch.setenv(config.TMDB_KEY_VAR, "key")
    client = cli.make_client(authenticated=True)
    assert isinstance(client, LetterboxdClient) and client.username == "Alice"
    assert client.account_path == config.account_dir("Alice")
    assert cli.make_client().username is None
    cache = cli.make_movie_cache(LetterboxdClient(session=FakeSession()))
    try:
        assert isinstance(cache, MovieCache)
        assert cache.path == clean_env / "cache" / "movies.sqlite"
    finally:
        cache.close()
    assert isinstance(cli.make_tmdb(), TmdbClient)


def test_login_failure_exit_3_through_a_command(clean_env, monkeypatch, capsys):
    bad = FakeResponse(200, load_fixture("login_failure.json"))
    session = FakeSession({("POST", "https://letterboxd.com/user/login.do"): bad})
    client = LetterboxdClient("alice", "wrong", session=session, account_dir=clean_env / "acct")
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    code, out, err = run(["watchlist", "list"], capsys)
    assert code == 3 and out == ""
    assert json.loads(err)["error"]["code"] == "auth"


@pytest.mark.parametrize(
    "args",
    [
        ["search", "x", "--limit", "0"],
        ["watchlist", "list", "--limit", "0"],
        ["diary", "list", "--limit", "0"],
        ["recommend-candidates", "--limit", "0"],
    ],
)
def test_limit_zero_is_usage_error(args, capsys):
    code, out, err = run(args, capsys)
    assert code == 2 and out == ""
    assert json.loads(err)["error"]["code"] == "usage"


# --- main() branches ---------------------------------------------------------------


def make_app(action):
    app = typer.Typer(add_completion=False)

    @app.callback()
    def root() -> None:
        """demo"""

    @app.command()
    def go() -> None:
        action()

    return app


def run_app(action, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["go"], cli=make_app(action))
    captured = capsys.readouterr()
    return exc.value.code, captured.out, captured.err


def test_unexpected_exception_is_exit_1_json_on_stderr(capsys):
    def boom():
        raise ConnectionError("https://secret.example/token=abc")

    code, out, err = run_app(boom, capsys)
    assert code == 1 and out == ""
    payload = json.loads(err)
    assert payload["error"]["code"] == "unexpected"
    assert "secret" not in err and "ConnectionError" in payload["error"]["message"]


def test_debug_env_prints_traceback_before_json(capsys, monkeypatch):
    monkeypatch.setenv("LBX_DEBUG", "1")

    def boom():
        raise ValueError("bug")

    code, out, err = run_app(boom, capsys)
    assert code == 1 and "Traceback" in err
    assert json.loads(err.strip().splitlines()[-1])["error"]["code"] == "unexpected"


def test_debug_traceback_never_prints_exception_messages(capsys, monkeypatch):
    monkeypatch.setenv("LBX_DEBUG", "1")

    key = "sk-" + "secret-123"  # built at runtime: source lines are part of a traceback

    def boom():
        try:
            raise KeyError(f"api_key={key}")
        except KeyError as inner:
            raise ValueError(f"https://x.example/?api_key={key}") from inner

    code, out, err = run_app(boom, capsys)
    assert code == 1 and "Traceback" in err and "ValueError" in err and "KeyError" in err
    assert "sk-secret-123" not in err


@pytest.mark.parametrize("value", ["0", "false", "", "no"])
def test_debug_env_falsy_values_do_not_print_traceback(capsys, monkeypatch, value):
    monkeypatch.setenv("LBX_DEBUG", value)

    def boom():
        raise ValueError("secret-key")

    code, out, err = run_app(boom, capsys)
    assert "Traceback" not in err and "secret-key" not in err


def test_curl_network_errors_map_to_exit_6_without_url(capsys):
    from curl_cffi.requests.exceptions import Timeout

    def slow():
        raise Timeout("Operation timed out for https://letterboxd.com/x?token=abc")

    code, out, err = run_app(slow, capsys)
    assert code == 6 and out == ""
    assert json.loads(err)["error"]["code"] == "blocked"
    assert "token" not in err


def test_abort_is_usage_error(capsys):
    def abort():
        raise typer.Abort()

    code, out, err = run_app(abort, capsys)
    assert code == 2 and out == ""
    assert json.loads(err)["error"]["code"] == "usage"


def test_nonzero_typer_exit_propagates(capsys):
    def leave():
        raise typer.Exit(3)

    code, out, err = run_app(leave, capsys)
    assert code == 3 and out == "" and err == ""


# --- truncation flag -----------------------------------------------------------------


def test_watchlist_list_reports_truncation(monkeypatch, tmp_path, capsys):
    page1 = FakeResponse(200, load_fixture("watchlist_page1.html"))  # two movies, has next
    session = FakeSession(
        {
            ("POST", "https://letterboxd.com/user/login.do"): FakeResponse(
                200, load_fixture("login_success.json")
            ),
            ("GET", "https://letterboxd.com/alice/watchlist/page/1/"): page1,
            ("GET", "https://letterboxd.com/alice/watchlist/page/2/"): FakeResponse(
                200, load_fixture("watchlist_last_page.html")
            ),
        }
    )
    client = LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["watchlist", "list", "--limit", "2"])
    out = json.loads(capsys.readouterr().out)
    assert len(out["movies"]) == 2 and out["truncated"] is True
    main(["watchlist", "list", "--limit", "3"])
    out = json.loads(capsys.readouterr().out)
    assert len(out["movies"]) == 3 and out["truncated"] is False
