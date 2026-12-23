"""The `_send` choke point: pacing, throttle signals, retry policy and challenge pages."""

import json
import math
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from conftest import FakeResponse, FakeSession, load_fixture, no_wait_pacer
from curl_cffi.requests.exceptions import DNSError, Timeout
from test_diary import SAVE_URL
from test_diary import make_client as diary_client

from lbxd.letterboxd import LOGIN_URL, LetterboxdClient
from lbxd.letterboxd.pacing import Budget
from lbxd.letterboxd.session import MAX_REDIRECTS
from lbxd.output import BlockedError, UpstreamChangedError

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
    assert client.budget.remaining() <= 60 - 30  # and charged to the budget


def test_second_signal_raises_blocked_with_retry_after(tmp_path):
    client, session, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): FakeResponse(403, text=CHALLENGE)}
    )
    with pytest.raises(BlockedError) as exc:
        client.get(MOVIE_URL)
    assert exc.value.exit_code == 6
    assert exc.value.details["status_code"] == 403
    assert exc.value.details["retry_after_seconds"] == math.ceil(
        pacer.retry_after("read", client._account_key)
    )
    assert exc.value.details["retry_after_seconds"] >= 30
    assert session.count("GET", MOVIE_URL) == 2


def test_plain_403_is_not_a_throttle_signal(tmp_path):
    # e.g. a private profile: no shared cooldown, no retry
    forbidden = FakeResponse(403, text="<html>Forbidden</html>")
    client, session, pacer = client_for(tmp_path, {("GET", MOVIE_URL): forbidden})
    assert client.get(MOVIE_URL) is forbidden
    assert session.count("GET", MOVIE_URL) == 1
    assert pacer.cooldown_remaining() == 0


def test_dns_style_failure_is_not_a_strike(tmp_path):
    def boom(_session):
        raise DNSError("no such host")

    client, session, pacer = client_for(tmp_path, {("GET", MOVIE_URL): boom})
    with pytest.raises(DNSError):
        client.get(MOVIE_URL)
    assert session.count("GET", MOVIE_URL) == 1
    assert pacer.cooldown_remaining() == 0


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


# redirects followed hop by hop

HOP_URL = "https://letterboxd.com/film/seven-samurai-2/"


def redirect(to):
    return FakeResponse(302, headers={"Location": to})


def test_throttle_on_a_redirect_hop_is_reported_and_the_retry_restarts_at_the_origin(tmp_path):
    ok = FakeResponse(200, "ok")
    client, session, pacer = client_for(
        tmp_path,
        {
            ("GET", MOVIE_URL): redirect(HOP_URL),
            ("GET", HOP_URL): [FakeResponse(429), ok],
        },
    )
    assert client.get(MOVIE_URL) is ok
    assert [u for _, u, _ in session.calls if u in (MOVIE_URL, HOP_URL)] == [
        MOVIE_URL,
        HOP_URL,
        MOVIE_URL,
        HOP_URL,
    ]
    assert max(sleeps(pacer)) >= 30


def test_a_redirect_loop_stops_at_the_limit_and_does_not_drain_the_pacer(tmp_path):
    client, session, _ = client_for(tmp_path, {("GET", MOVIE_URL): redirect(MOVIE_URL)})
    with pytest.raises(UpstreamChangedError):
        client.get(MOVIE_URL)
    assert session.count("GET", MOVIE_URL) == MAX_REDIRECTS + 1


def test_a_network_error_on_a_hop_is_a_signal_and_retried(tmp_path):
    def boom(_session):
        raise Timeout("slow")

    client, session, _ = client_for(
        tmp_path,
        {
            ("GET", MOVIE_URL): redirect(HOP_URL),
            ("GET", HOP_URL): [boom, FakeResponse(200, "ok")],
        },
    )
    assert client.get(MOVIE_URL).text == "ok"
    assert session.count("GET", HOP_URL) == 2


def test_cookies_rotated_by_the_warm_up_alone_do_not_rewrite_the_session_file(tmp_path):
    cached_session(tmp_path)
    client, session, _ = client_for(
        tmp_path, {("POST", ADD_URL): FakeResponse(200, json_data=OK_JSON)}
    )
    saves = []
    client._save_cookies = lambda: saves.append(1)
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert saves == []  # the warm-up rotated the CSRF cookie before the snapshot was taken


def test_a_local_pacer_error_after_a_successful_login_does_not_fail(tmp_path):
    client, session, pacer = client_for(
        tmp_path,
        {
            ("POST", LOGIN_URL): login_ok(),
            ("POST", ADD_URL): FakeResponse(200, json_data=OK_JSON),
        },
    )
    real = pacer.report

    def flaky(signal, retry_after=None):
        if not signal:
            raise OSError("disk full")
        real(signal, retry_after)

    pacer.report = flaky
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", LOGIN_URL) == 1


def test_a_write_retries_once_after_a_timeout(tmp_path):
    cached_session(tmp_path)

    def boom(_session):
        raise Timeout("slow")

    client, session, pacer = client_for(
        tmp_path, {("POST", ADD_URL): [boom, FakeResponse(200, json_data=OK_JSON)]}
    )
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 2
    assert max(sleeps(pacer)) >= 30


def test_retry_after_on_a_writes_retry_drives_the_cooldown(tmp_path):
    cached_session(tmp_path)
    throttled = FakeResponse(429, headers={"Retry-After": "120"})
    client, session, pacer = client_for(
        tmp_path,
        {("POST", ADD_URL): [throttled, FakeResponse(200, json_data=OK_JSON)]},
        budget=3600,
    )
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert max(sleeps(pacer)) >= 119


def test_a_challenge_on_a_write_is_blocked_after_one_retry(tmp_path):
    cached_session(tmp_path)
    client, session, _ = client_for(
        tmp_path, {("POST", ADD_URL): FakeResponse(403, text=CHALLENGE)}
    )
    with pytest.raises(BlockedError):
        client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 2


# review fixes


def test_a_503_challenge_with_cf_mitigated_is_a_throttle_signal(tmp_path):
    challenge = FakeResponse(503, text="<html></html>", headers={"cf-mitigated": "challenge"})
    client, session, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): [challenge, FakeResponse(200, "ok")]}
    )
    assert client.get(MOVIE_URL).text == "ok"
    assert max(sleeps(pacer)) >= 30


def test_a_plain_503_is_not_a_throttle_signal(tmp_path):
    plain = FakeResponse(503, text="down")
    client, session, pacer = client_for(tmp_path, {("GET", MOVIE_URL): plain})
    assert client.get(MOVIE_URL) is plain
    assert pacer.cooldown_remaining() == 0


def test_a_redirect_to_another_scheme_is_refused_before_a_request(tmp_path):
    client, session, _ = client_for(
        tmp_path, {("GET", MOVIE_URL): redirect("ftp://letterboxd.com/x")}
    )
    with pytest.raises(UpstreamChangedError):
        client.get(MOVIE_URL)
    assert len(session.calls) == 2  # warm-up and the one request, no hop


def test_a_retried_write_sends_the_current_csrf_token(tmp_path):
    cached_session(tmp_path)

    def rotate(session):
        session.cookies["com.xk72.webparts.csrf"] = "rotated"
        return FakeResponse(429)

    client, session, _ = client_for(
        tmp_path, {("POST", ADD_URL): [rotate, FakeResponse(200, json_data=OK_JSON)]}
    )
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    posts = [kw["data"]["__csrf"] for m, _, kw in session.calls if m == "POST"]
    assert len(posts) == 2 and posts[1] == "rotated" and posts[0] != "rotated"


def test_a_pacer_failure_after_a_timeout_does_not_mask_the_network_error(tmp_path):
    client, session, pacer = client_for(tmp_path, {})

    def boom(_session):
        raise Timeout("slow")

    session.routes[("GET", MOVIE_URL)] = boom

    def broken(signal, retry_after=None):
        raise OSError("disk full")

    pacer.report = broken
    with pytest.raises(Timeout):
        client.get(MOVIE_URL)
    assert session.count("GET", MOVIE_URL) == 1


def test_a_lock_timeout_after_a_success_does_not_fail_the_request(tmp_path):
    from lbxd.output import LbxdError

    ok = FakeResponse(200, "ok")
    client, _, pacer = client_for(tmp_path, {("GET", MOVIE_URL): ok})
    real = pacer.report

    def failing(signal, retry_after=None):
        if not signal:
            raise LbxdError("Timed out waiting for a lock file")
        real(signal, retry_after)

    pacer.report = failing
    assert client.get(MOVIE_URL) is ok


def test_a_login_timeout_reports_the_login_window(tmp_path):
    def boom(_session):
        raise Timeout("slow")

    client, _, pacer = client_for(tmp_path, {("POST", LOGIN_URL): boom})
    with pytest.raises(BlockedError) as exc:
        client.login()
    assert exc.value.details["retry_after_seconds"] >= 300


def test_rotated_cookies_do_not_overwrite_a_fresher_session_file(tmp_path):
    cached_session(tmp_path)

    def rotate(session):
        session.cookies["com.xk72.webparts.csrf"] = "rotated"
        # another process logs in and saves a newer session meanwhile
        (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "fresh"}))
        return FakeResponse(200, json_data=OK_JSON)

    client, _, _ = client_for(tmp_path, {("POST", ADD_URL): rotate})
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert json.loads((tmp_path / "session.json").read_text()) == {
        "com.xk72.webparts.csrf": "fresh"
    }


def test_a_timed_out_watchlist_write_with_a_refused_retry_still_invalidates_caches(tmp_path):
    from lbxd import listcache
    from lbxd.listcache import ListCache

    cached_session(tmp_path)

    def boom(_session):
        raise Timeout("slow")

    client, session, pacer = client_for(
        tmp_path,
        {
            ("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html")),
            ("POST", ADD_URL): boom,
        },
        budget=0,  # the retry's cooldown does not fit
    )
    cache = ListCache(tmp_path, "watchlist")
    cache.store([{"slug": "x"}], complete=True, since=None, generation=0)
    with pytest.raises(BlockedError):
        client.watchlist_add("seven-samurai")
    assert cache.serve(1) is None
    assert listcache.WATCHLIST == "watchlist"


def test_a_503_with_a_challenge_body_is_a_throttle_signal(tmp_path):
    challenge = FakeResponse(503, text="<script>window._cf_chl_opt={}</script>")
    client, _, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): [challenge, FakeResponse(200, "ok")]}
    )
    assert client.get(MOVIE_URL).text == "ok"
    assert max(sleeps(pacer)) >= 30


def test_a_pacer_failure_while_reporting_a_429_keeps_the_blocked_answer(tmp_path):
    client, _, pacer = client_for(
        tmp_path, {("GET", MOVIE_URL): FakeResponse(429, headers={"Retry-After": "90"})}
    )

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    pacer.report = broken
    with pytest.raises(BlockedError) as caught:
        client.get(MOVIE_URL)
    assert caught.value.details == {"status_code": 429, "retry_after_seconds": 90}
