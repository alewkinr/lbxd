"""The `_send` choke point: pacing, throttle signals, retry policy and challenge pages."""

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from conftest import FakeResponse, FakeSession, load_fixture, no_wait_pacer
from curl_cffi.requests.exceptions import Timeout
from test_diary import SAVE_URL
from test_diary import make_client as diary_client

from lbx.letterboxd import LOGIN_URL, LetterboxdClient
from lbx.letterboxd.pacing import Budget
from lbx.output import BlockedError

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"
ADD_URL = "https://letterboxd.com/film/seven-samurai/add-to-watchlist/"
SEARCH_URL = "https://letterboxd.com/s/search/x/?adult"
PAGE_URL = "https://letterboxd.com/alice/watchlist/page/1/"
CHALLENGE = "<html><title>Just a moment...</title></html>"
OK_JSON = {"result": True}


def login_ok():
    return FakeResponse(200, json_data=json.loads(load_fixture("login_success.json")))


def client_for(tmp_path, routes, *, budget=60, **pacer_kw):
    session = FakeSession(routes)
    pacer = no_wait_pacer(tmp_path, **pacer_kw)
    client = LetterboxdClient(
        "alice", "pw", session=session, account_dir=tmp_path, pacer=pacer, budget=Budget(budget)
    )
    return client, session, pacer


def cached_session(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))


def sleeps(pacer):
    return pacer.fake_clock.sleeps


def test_429_then_200_get_is_retried_once(tmp_path):
    ok = FakeResponse(200, "<html></html>")
    client, session, pacer = client_for(tmp_path, {("GET", MOVIE_URL): [FakeResponse(429), ok]})
    assert client.get(MOVIE_URL) is ok
    assert session.count("GET", MOVIE_URL) == 2
    assert max(sleeps(pacer)) >= 30  # the shared cooldown was waited out


def test_second_signal_raises_blocked_with_retry_after(tmp_path):
    client, session, _ = client_for(tmp_path, {("GET", MOVIE_URL): FakeResponse(403)})
    with pytest.raises(BlockedError) as exc:
        client.get(MOVIE_URL)
    assert exc.value.exit_code == 6
    assert exc.value.details["status_code"] == 403
    assert exc.value.details["retry_after_seconds"] >= 1
    assert session.count("GET", MOVIE_URL) == 2


def test_retry_after_seconds_drives_the_cooldown(tmp_path):
    throttled = FakeResponse(429, headers={"Retry-After": "120"})
    client, _, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): [throttled, FakeResponse(200, "ok")]}, budget=3600
    )
    client.get(MOVIE_URL)
    assert max(sleeps(pacer)) >= 119


def test_retry_after_http_date_drives_the_cooldown(tmp_path):
    client, session, pacer = client_for(tmp_path, {}, budget=3600)
    when = datetime.fromtimestamp(pacer.now(), UTC) + timedelta(seconds=200)
    throttled = FakeResponse(429, headers={"Retry-After": format_datetime(when, usegmt=True)})
    session.routes[("GET", MOVIE_URL)] = [throttled, FakeResponse(200, "ok")]
    client.get(MOVIE_URL)
    assert 199 <= max(sleeps(pacer)) <= 201


def test_malformed_retry_after_falls_back_to_the_base_cooldown(tmp_path):
    throttled = FakeResponse(429, headers={"Retry-After": "soon"})
    client, _, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): [throttled, FakeResponse(200, "ok")]}
    )
    client.get(MOVIE_URL)
    assert 29 <= max(sleeps(pacer)) < 40


def test_timeout_is_a_signal_and_reads_are_retried(tmp_path):
    def boom(_session):
        raise Timeout("slow")

    client, session, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): [boom, FakeResponse(200, "ok")]}
    )
    assert client.get(MOVIE_URL).text == "ok"
    assert session.count("GET", MOVIE_URL) == 2
    assert max(sleeps(pacer)) >= 30


def test_repeated_timeout_is_reraised(tmp_path):
    def boom(_session):
        raise Timeout("slow")

    client, session, _ = client_for(tmp_path, {("GET", MOVIE_URL): boom})
    with pytest.raises(Timeout):
        client.get(MOVIE_URL)
    assert session.count("GET", MOVIE_URL) == 2


def assert_blocked_challenge(exc):
    assert exc.value.exit_code == 6
    assert exc.value.details["retry_after_seconds"] >= 1


def test_challenge_on_warm_up(tmp_path):
    client, session, _ = client_for(
        tmp_path, {("GET", "https://letterboxd.com"): FakeResponse(200, CHALLENGE)}
    )
    with pytest.raises(BlockedError) as exc:
        client.csrf()
    assert_blocked_challenge(exc)
    assert session.count("GET", "https://letterboxd.com") == 2


def test_challenge_on_search(tmp_path):
    client, _, _ = client_for(tmp_path, {("GET", SEARCH_URL): FakeResponse(200, CHALLENGE)})
    with pytest.raises(BlockedError) as exc:
        client.search("x")
    assert_blocked_challenge(exc)


def test_challenge_on_authed_page(tmp_path):
    cached_session(tmp_path)
    client, session, _ = client_for(tmp_path, {("GET", PAGE_URL): FakeResponse(200, CHALLENGE)})
    with pytest.raises(BlockedError) as exc:
        client.watchlist_list()
    assert_blocked_challenge(exc)
    assert session.count("POST", LOGIN_URL) == 0  # a challenge is not a logout


def test_challenge_on_login_is_not_retried(tmp_path):
    client, session, _ = client_for(tmp_path, {("POST", LOGIN_URL): FakeResponse(200, CHALLENGE)})
    with pytest.raises(BlockedError) as exc:
        client.login()
    assert_blocked_challenge(exc)
    assert session.count("POST", LOGIN_URL) == 1


def test_challenge_on_json_write(tmp_path):
    cached_session(tmp_path)
    client, _, _ = client_for(tmp_path, {("POST", ADD_URL): FakeResponse(200, CHALLENGE)})
    with pytest.raises(BlockedError) as exc:
        client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert_blocked_challenge(exc)


def test_each_redirect_hop_acquires_the_pacer(tmp_path):
    hop = FakeResponse(301, headers={"Location": "/film/new/"})
    client, session, pacer = client_for(
        tmp_path,
        {
            ("GET", MOVIE_URL): hop,
            ("GET", "https://letterboxd.com/film/new/"): FakeResponse(200, "final"),
        },
    )
    calls = []
    real = pacer.acquire
    pacer.acquire = lambda kind, **kw: (calls.append(kind), real(kind, **kw))[1]
    client._warmed = True
    assert client.get(MOVIE_URL).text == "final"
    assert calls == ["read", "read"]
    assert all(kw["allow_redirects"] is False for _, _, kw in session.calls)


def test_redirect_to_login_is_returned_not_followed(tmp_path):
    redirect = FakeResponse(302, headers={"Location": "/user/login/"})
    client, session, _ = client_for(tmp_path, {("GET", MOVIE_URL): redirect})
    client._warmed = True
    assert client.get(MOVIE_URL) is redirect
    assert len(session.calls) == 1


def test_get_with_allow_redirects_false_does_not_follow(tmp_path):
    hop = FakeResponse(301, headers={"Location": "/film/new/"})
    client, session, _ = client_for(tmp_path, {("GET", MOVIE_URL): hop})
    client._warmed = True
    assert client.get(MOVIE_URL, allow_redirects=False) is hop
    assert len(session.calls) == 1


def test_login_is_never_retried_on_a_signal(tmp_path):
    client, session, _ = client_for(tmp_path, {("POST", LOGIN_URL): FakeResponse(429)})
    with pytest.raises(BlockedError):
        client.login()
    assert session.count("POST", LOGIN_URL) == 1


def test_diary_save_is_never_retried_on_a_signal(tmp_path):
    client, session = diary_client(tmp_path, {("POST", SAVE_URL): FakeResponse(429)})
    with pytest.raises(BlockedError):
        client.diary_add("seven-samurai")
    assert session.count("POST", SAVE_URL) == 1


def test_watchlist_add_retries_once(tmp_path):
    cached_session(tmp_path)
    ok = FakeResponse(200, json_data=OK_JSON)
    client, session, _ = client_for(
        tmp_path,
        {
            ("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html")),
            ("POST", ADD_URL): [FakeResponse(429), ok],
        },
    )
    assert client.watchlist_add("seven-samurai").slug == "seven-samurai"
    assert session.count("POST", ADD_URL) == 2


def test_cooldown_longer_than_the_budget_fails_before_any_request(tmp_path):
    client, session, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): FakeResponse(200, "ok")}, budget=0
    )
    pacer.report(True)
    with pytest.raises(BlockedError) as exc:
        client.get(MOVIE_URL)
    assert exc.value.details["retry_after_seconds"] >= 1
    assert session.calls == []


def test_cookies_rotated_after_login_are_saved(tmp_path):
    def rotate(session):
        session.cookies["rotated"] = "new"
        return FakeResponse(200, json_data=OK_JSON)

    client, _, _ = client_for(
        tmp_path, {("POST", LOGIN_URL): login_ok(), ("POST", ADD_URL): rotate}
    )
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    saved = json.loads((tmp_path / "session.json").read_text())
    assert "rotated" in {c["name"] for c in saved["cookies"]}


def test_a_local_pacer_error_after_a_successful_write_does_not_fail(tmp_path):
    cached_session(tmp_path)
    client, session, pacer = client_for(
        tmp_path, {("POST", ADD_URL): FakeResponse(200, json_data=OK_JSON)}
    )
    real = pacer.report

    def flaky(signal, retry_after=None):
        if not signal:
            raise OSError("disk full")
        real(signal, retry_after)

    pacer.report = flaky
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 1


def test_redirect_without_location_is_returned(tmp_path):
    redirect = FakeResponse(302)
    client, session, _ = client_for(tmp_path, {("GET", MOVIE_URL): redirect})
    client._warmed = True
    assert client.get(MOVIE_URL) is redirect
    assert len(session.calls) == 1


def test_a_cookie_cache_write_error_after_an_authed_request_does_not_fail(tmp_path):
    def rotate(session):
        session.cookies["rotated"] = "new"
        return FakeResponse(200, json_data=OK_JSON)

    cached_session(tmp_path)
    client, session, _ = client_for(tmp_path, {("POST", ADD_URL): rotate})

    def broken():
        raise OSError("read-only")

    client._save_cookies = broken
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 1
