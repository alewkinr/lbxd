"""CLI wiring that other test files bypass: real factories, env errors, main() branches."""

import json

import pytest
import typer
from conftest import FakeResponse, FakeSession, load_fixture
from curl_cffi.requests.exceptions import RequestException

from lbxd import cli, config
from lbxd.cli import main
from lbxd.letterboxd import LetterboxdClient
from lbxd.moviecache import MovieCache
from lbxd.tmdb import TmdbClient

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
    assert config.USERNAME_VAR in payload["error"]["message"]


def test_recommend_without_tmdb_key_fails_before_any_export_work(clean_env, monkeypatch, capsys):
    monkeypatch.setenv(config.USERNAME_VAR, "alice")
    monkeypatch.setenv(config.PASSWORD_VAR, "pw")
    monkeypatch.setattr(
        cli, "make_client", lambda **_kw: pytest.fail("export work started without a TMDB key")
    )
    code, out, err = run(["recommend-candidates"], capsys)
    assert code == 3 and out == ""
    assert config.TMDB_KEY_VAR in json.loads(err)["error"]["message"]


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
    error = json.loads(err)["error"]
    assert error["code"] == "auth"
    assert error["message"] == (
        "Letterboxd login failed: Invalid username or password. "
        "Check LBXD_USERNAME and LBXD_PASSWORD"
    )


@pytest.mark.parametrize(
    "args",
    [
        ["search", "x", "--page-size", "0"],
        ["watchlist", "list", "--page-size", "0"],
        ["diary", "list", "--page-size", "0"],
        ["recommend-candidates", "--page-size", "0"],
    ],
)
def test_page_size_zero_is_usage_error(args, capsys):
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
    monkeypatch.setenv("LBXD_DEBUG", "1")

    def boom():
        raise ValueError("bug")

    code, out, err = run_app(boom, capsys)
    assert code == 1 and "Traceback" in err
    assert json.loads(err.strip().splitlines()[-1])["error"]["code"] == "unexpected"


def test_debug_traceback_never_prints_exception_messages(capsys, monkeypatch):
    monkeypatch.setenv("LBXD_DEBUG", "1")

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
    monkeypatch.setenv("LBXD_DEBUG", value)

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


# --- next page token -----------------------------------------------------------------


def test_watchlist_list_reports_a_next_page(monkeypatch, tmp_path, capsys):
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
    main(["watchlist", "list", "--page-size", "2"])
    out = json.loads(capsys.readouterr().out)
    assert len(out["movies"]) == 2 and out["next_page_token"]
    main(["watchlist", "list", "--page-size", "3"])
    out = json.loads(capsys.readouterr().out)
    assert len(out["movies"]) == 3 and out["next_page_token"] == ""


# --- throttling: --max-wait, retry hints ---------------------------------------------

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"


@pytest.fixture
def paced(monkeypatch, tmp_path):
    """The real make_client over a FakeSession and a seedable no-wait pacer."""
    from conftest import no_wait_pacer

    from lbxd.letterboxd import session as lb_session

    fake = FakeSession(
        {("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html"))}
    )
    pacer = no_wait_pacer(tmp_path)
    monkeypatch.setattr(lb_session, "new_session", lambda: fake)
    monkeypatch.setattr(lb_session, "default_pacer", lambda: pacer)
    monkeypatch.setattr(cli, "_budget", None)
    return fake, pacer


def test_max_wait_zero_with_cooldown_fails_fast_and_sends_nothing(paced, capsys):
    fake, pacer = paced
    pacer.report(True)  # a throttle signal seeded by an earlier process
    code, out, err = run(["--max-wait", "0", "movie", "seven-samurai"], capsys)
    assert code == 6 and out == ""
    error = json.loads(err)["error"]
    assert error["code"] == "blocked"
    assert error["details"]["retry_after_seconds"] == 31  # cooldown, then one halved-rate token
    assert fake.calls == []


def test_max_wait_zero_still_succeeds_when_tokens_are_available(paced, capsys):
    fake, _ = paced
    main(["--max-wait", "0", "movie", "seven-samurai"])
    assert json.loads(capsys.readouterr().out)["movie"]["slug"] == "seven-samurai"
    assert fake.count("GET", MOVIE_URL) == 1


def test_max_wait_from_environment(paced, monkeypatch, capsys):
    _, pacer = paced
    pacer.report(True)
    monkeypatch.setenv("LBXD_MAX_WAIT", "0")
    code, _, err = run(["movie", "seven-samurai"], capsys)
    assert code == 6 and json.loads(err)["error"]["details"]["retry_after_seconds"] == 31


def test_cooldown_within_the_budget_is_waited_out(paced, capsys):
    fake, pacer = paced
    pacer.report(True)
    main(["--max-wait", "60", "movie", "seven-samurai"])
    assert fake.count("GET", MOVIE_URL) == 1
    sleeps = pacer.fake_clock.sleeps
    assert sleeps[0] == 30.0  # the cooldown, then only short pacing waits: the bucket is empty
    assert all(x < 5 for x in sleeps[1:])


def test_a_long_run_of_paced_requests_does_not_exhaust_the_budget(tmp_path):
    from conftest import no_wait_pacer

    from lbxd.letterboxd.pacing import Budget

    fake = FakeSession(
        {("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html"))}
    )
    pacer = no_wait_pacer(tmp_path, rate=1.0, burst=1)
    budget = Budget(0)  # any pacing wait charged to it would raise BlockedError
    client = LetterboxdClient(session=fake, pacer=pacer, budget=budget)
    for _ in range(30):
        client.get_movie("seven-samurai")
    assert pacer.fake_clock.sleeps  # it did wait for tokens
    assert budget.remaining() == 0


@pytest.mark.parametrize("value", ["abc", "-1", "3601", "nan"])
def test_invalid_max_wait_option_exits_2(value, paced, capsys):
    fake, _ = paced
    code, out, err = run(["--max-wait", value, "movie", "seven-samurai"], capsys)
    assert code == 2 and out == ""
    assert json.loads(err)["error"]["code"] == "usage"
    assert fake.calls == []


@pytest.mark.parametrize(
    ("name", "value"),
    [("LBXD_MAX_WAIT", "soon"), ("LBXD_RATE", "0"), ("LBXD_RATE", "fast"), ("LBXD_BURST", "99")],
)
def test_invalid_settings_exit_2(name, value, tmp_path, monkeypatch, capsys):
    from lbxd.letterboxd import pacing
    from lbxd.letterboxd import session as lb_session

    monkeypatch.setattr(lb_session, "new_session", lambda: FakeSession())
    monkeypatch.setattr(lb_session, "default_pacer", lambda: pacing.Pacer(tmp_path / "pacing"))
    monkeypatch.setattr(cli, "_budget", None)
    monkeypatch.setenv(name, value)
    code, out, err = run(["movie", "seven-samurai"], capsys)
    assert code == 2 and out == ""
    error = json.loads(err)["error"]
    assert error["code"] == "usage" and name in error["message"]


def test_network_error_carries_retry_after_when_a_cooldown_is_active(paced, capsys):
    from curl_cffi.requests.exceptions import Timeout

    _, pacer = paced
    pacer.report(True)

    def slow():
        raise Timeout("timed out")

    code, _, err = run_app(slow, capsys)
    payload = json.loads(err)
    assert code == 6
    assert payload["error"]["details"] == {"retry_after_seconds": 31}  # cooldown + token refill
    assert set(payload) == {"status", "error"}
    assert set(payload["error"]) == {"code", "message", "details"}


def test_network_error_without_a_cooldown_keeps_empty_details(paced, capsys):
    from curl_cffi.requests.exceptions import Timeout

    def slow():
        raise Timeout("timed out")

    code, _, err = run_app(slow, capsys)
    assert code == 6 and json.loads(err)["error"]["details"] == {}


def test_one_budget_is_shared_by_every_client_of_an_invocation(paced):
    cli.root(version=False, max_wait="5")
    first, second = cli.make_client(), cli.make_client()
    assert first.budget is second.budget and first.budget.seconds == 5


def test_shared_budget_falls_back_to_the_environment_when_the_callback_did_not_run(
    monkeypatch,
):
    monkeypatch.setattr(cli, "_budget", None)
    monkeypatch.setenv("LBXD_MAX_WAIT", "42")
    assert cli._shared_budget().seconds == 42
    assert cli._shared_budget() is cli._shared_budget()  # one budget per invocation


def test_cooldown_details_is_empty_when_the_pacer_state_is_unusable(monkeypatch):
    from lbxd.letterboxd import session as lb_session

    def broken():
        raise OSError("read-only")

    monkeypatch.setattr(lb_session, "default_pacer", broken)
    err = cli._error_for(RequestException("boom"))
    assert err.code == "blocked" and not err.details


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("lbxd ", ["watchlist", "diary", "recommend-candidates"]),
        ("lbxd watchlist ", ["list", "add", "remove"]),
        ("lbxd diary add --", ["--date", "--rating", "--liked", "--rewatch"]),
    ],
)
def test_shell_completion_offers_commands_and_options(
    typed, expected, clean_env, monkeypatch, capsys
):
    monkeypatch.setattr("sys.argv", ["lbxd"])  # the variable name comes from the program name
    monkeypatch.setenv("_LBXD_COMPLETE", "complete_zsh")
    monkeypatch.setenv("_TYPER_COMPLETE_ARGS", typed)
    code, out, err = run([], capsys)
    assert code == 0 and err == ""
    assert all(f'"{word}"' in out for word in expected)
