import json
import stat

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbxd import cli
from lbxd.cli import main
from lbxd.letterboxd import (
    LOGIN_URL,
    LetterboxdClient,
    check_json_result,
    parse_movie_page,
    slug_from_url,
)
from lbxd.output import (
    AuthError,
    BlockedError,
    NotFoundError,
    RejectedError,
    UpstreamChangedError,
    UsageError,
)

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"
ADD_URL = "https://letterboxd.com/film/seven-samurai/add-to-watchlist/"


def login_ok():
    return FakeResponse(200, json_data=json.loads(load_fixture("login_success.json")))


def login_bad():
    return FakeResponse(200, json_data=json.loads(load_fixture("login_failure.json")))


def make_client(tmp_path, routes, **kw):
    session = FakeSession(routes)
    client = LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path, **kw)
    return client, session


# --- parsing ---------------------------------------------------------------------


def test_parse_movie_page():
    movie = parse_movie_page(load_fixture("movie_seven_samurai.html"))
    assert movie.slug == "seven-samurai"
    assert movie.title == "Seven Samurai"
    assert movie.year == 1954
    assert movie.directors == ["Akira Kurosawa"]
    assert movie.letterboxd_id == "51716"
    assert movie.short_id == "2axi"
    assert movie.tmdb_id == 346
    assert movie.tmdb_category == "movie"
    assert movie.to_dict(include_tmdb=True)["tmdb_id"] == 346
    assert "tmdb_id" not in movie.to_dict(include_tmdb=False)


def test_parse_movie_page_tv_link():
    page = load_fixture("movie_seven_samurai.html").replace(
        "themoviedb.org/movie/346/", "themoviedb.org/tv/999/"
    )
    movie = parse_movie_page(page)
    assert (movie.tmdb_category, movie.tmdb_id) == ("tv", 999)


def test_parse_movie_page_missing_tmdb_link():
    page = load_fixture("movie_seven_samurai.html").replace('data-track-action="TMDB"', "")
    movie = parse_movie_page(page)
    assert movie.tmdb_id is None and movie.tmdb_category is None
    assert "tmdb_id" not in movie.to_dict()


def test_parse_movie_page_markup_changed():
    with pytest.raises(UpstreamChangedError) as exc:
        parse_movie_page("<html><body><p>nothing</p></body></html>")
    assert exc.value.exit_code == 5


@pytest.mark.parametrize(
    "value,expected",
    [
        ("seven-samurai", "seven-samurai"),
        ("https://letterboxd.com/film/seven-samurai/", "seven-samurai"),
        ("letterboxd.com/film/seven-samurai/crew/", "seven-samurai"),
        ("https://example.com/film/x/", None),
        ("Seven Samurai", None),
    ],
)
def test_slug_from_url(value, expected):
    assert slug_from_url(value) == expected


# --- response classification --------------------------------------------------------


@pytest.mark.parametrize(
    "res,exc",
    [
        (
            FakeResponse(200, json_data={"result": False, "errorCodes": ["must.be.logged.in"]}),
            AuthError,
        ),
        (FakeResponse(404, text="x"), NotFoundError),
        (FakeResponse(403, text="x"), BlockedError),
        (FakeResponse(429, text="x"), BlockedError),
        (FakeResponse(200, json_data={"result": False, "messages": ["no"]}), RejectedError),
        (FakeResponse(200, json_data={"something": 1}), UpstreamChangedError),
        (FakeResponse(200, text="<html>"), UpstreamChangedError),
    ],
)
def test_check_json_result_classification(res, exc):
    with pytest.raises(exc):
        check_json_result(res, "test")


def test_rejected_carries_messages():
    res = FakeResponse(200, json_data={"result": False, "messages": ["Nope"], "errorCodes": []})
    with pytest.raises(RejectedError) as e:
        check_json_result(res, "test")
    assert e.value.message.endswith(": Nope")
    assert e.value.exit_code == 7


def test_check_json_result_success():
    assert check_json_result(FakeResponse(200, json_data={"result": True}), "t")["result"] is True


# --- login and session cache -------------------------------------------------------


def test_login_success_saves_cookies_0600(tmp_path):
    client, session = make_client(tmp_path, {("POST", LOGIN_URL): login_ok()})
    client.login()
    post = [c for c in session.calls if c[0] == "POST"][0]
    assert post[2]["data"]["username"] == "alice"
    assert post[2]["data"]["__csrf"].startswith("csrf-")
    path = tmp_path / "session.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json.loads(path.read_text())
    assert [c["name"] for c in saved["cookies"]] == ["com.xk72.webparts.csrf"]


def test_session_dir_is_private_and_write_is_atomic(tmp_path):
    account = tmp_path / "accounts" / "alice"
    client, _ = make_client(account, {("POST", LOGIN_URL): login_ok()})
    client.login()
    assert stat.S_IMODE(account.stat().st_mode) == 0o700
    assert sorted(p.name for p in account.iterdir()) == [
        "session.json",
        "session.lock",
    ]  # no temp file left


def test_concurrent_saves_use_distinct_temp_files(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, {})
    client.session.cookies["com.xk72.webparts.csrf"] = "tok"
    temps = []
    real_replace = __import__("os").replace
    monkeypatch.setattr(
        "lbxd.filelock.os.replace", lambda a, b: (temps.append(a), real_replace(a, b))
    )
    client._save_cookies()
    client._save_cookies()
    assert temps[0] != temps[1]


def test_cookie_attributes_survive_the_cache(tmp_path):
    from curl_cffi import requests

    first = requests.Session()
    cookie_args = dict(name="com.xk72.webparts.csrf", value="tok", domain="letterboxd.com")
    first.cookies.set(**cookie_args, secure=True)
    client = LetterboxdClient("alice", "pw", session=first, account_dir=tmp_path)
    client._save_cookies()
    (saved,) = json.loads((tmp_path / "session.json").read_text())["cookies"]
    assert saved["secure"] is True and saved["domain"] == "letterboxd.com"

    second = requests.Session()
    restored = LetterboxdClient("alice", "pw", session=second, account_dir=tmp_path)
    assert restored._load_cookies()
    (cookie,) = list(second.cookies.jar)
    assert cookie.secure is True and cookie.domain == "letterboxd.com"
    assert cookie.domain_specified == saved["domain_specified"]


def test_expired_cached_cookie_is_not_restored(tmp_path):
    record = {"value": "old", "domain": "letterboxd.com", "path": "/", "secure": True, "expires": 1}
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": record}))
    client, _ = make_client(tmp_path, {})
    assert client._load_cookies() is False


def test_sign_in_inside_a_film_path_is_not_a_login_redirect():
    from lbxd.letterboxd.session import page_logged_out

    inside = FakeResponse(302, headers={"location": "/film/sign-in/"})
    assert page_logged_out(inside) is False
    login = FakeResponse(302, headers={"location": "https://letterboxd.com/sign-in/"})
    assert page_logged_out(login) is True
    page = FakeResponse(200, text='<html><a href="/film/sign-in/">Sign In (1999)</a></html>')
    assert page_logged_out(page) is False


class _Cookie:
    def __init__(self, value, domain, path="/"):
        self.name, self.value, self.domain, self.path = (
            "com.xk72.webparts.csrf",
            value,
            domain,
            path,
        )


class _ScopedJar:
    """Cookie container whose name lookup conflicts, like curl_cffi with duplicates."""

    def __init__(self, cookies):
        self.jar = _Iterable(cookies)

    def get(self, name, *args, **kwargs):
        raise RuntimeError("CookieConflict")

    def __setitem__(self, name, value):
        pass


class _Iterable(list):
    def set_cookie(self, cookie):
        self.append(cookie)


def _client_with_cookies(tmp_path, cookies):
    session = FakeSession()
    session.cookies = _ScopedJar(cookies)
    return LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path)


def test_csrf_prefers_latest_letterboxd_cookie_on_conflict(tmp_path):
    client = _client_with_cookies(
        tmp_path,
        [
            _Cookie("other", "example.com"),
            _Cookie("old", ".letterboxd.com"),
            _Cookie("new", "letterboxd.com"),
        ],
    )
    assert client.csrf() == "new"


def test_csrf_cookie_is_chosen_by_the_request_path(tmp_path):
    client = _client_with_cookies(
        tmp_path,
        [
            _Cookie("root", "letterboxd.com", "/"),
            _Cookie("scoped", "letterboxd.com", "/user"),
            _Cookie("elsewhere", "letterboxd.com", "/film/ran"),
        ],
    )
    assert client.csrf("/s/save-diary-entry") == "root"
    assert client.csrf("/user/login.do") == "scoped"
    assert client.csrf("/film/ran/add-to-watchlist/") == "elsewhere"
    assert client.csrf("/film/random/") == "root"  # a path prefix must end at a boundary


def test_same_named_cookies_keep_their_scope_in_the_cache(tmp_path):
    from curl_cffi import requests

    first = requests.Session()
    first.cookies.set("com.xk72.webparts.csrf", "root", domain="letterboxd.com", path="/")
    first.cookies.set("com.xk72.webparts.csrf", "scoped", domain="letterboxd.com", path="/user")
    client = LetterboxdClient("alice", "pw", session=first, account_dir=tmp_path)
    client._save_cookies()
    saved = json.loads((tmp_path / "session.json").read_text())["cookies"]
    assert sorted((c["path"], c["value"]) for c in saved) == [("/", "root"), ("/user", "scoped")]

    restored = LetterboxdClient("alice", "pw", session=requests.Session(), account_dir=tmp_path)
    assert restored._load_cookies()
    assert restored.csrf("/user/login.do") == "scoped"
    assert restored.csrf("/film/x/") == "root"


def test_login_failure_is_auth_error(tmp_path):
    client, _ = make_client(tmp_path, {("POST", LOGIN_URL): login_bad()})
    with pytest.raises(AuthError) as exc:
        client.login()
    assert exc.value.exit_code == 3
    assert "pw" not in json.dumps(exc.value.to_payload())
    assert not (tmp_path / "session.json").exists()


def test_login_without_credentials(tmp_path):
    client = LetterboxdClient(session=FakeSession(), account_dir=tmp_path)
    with pytest.raises(AuthError):
        client.login()


def test_cookie_reuse_skips_login(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "cached"}))
    routes = {("POST", ADD_URL): FakeResponse(200, json_data={"result": True})}
    client, session = make_client(tmp_path, routes)
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", LOGIN_URL) == 0
    assert session.calls[-1][2]["data"]["__csrf"] == "cached"


def test_relogin_once_after_logged_out_signal(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "stale"}))
    logged_out = FakeResponse(200, json_data={"result": False, "errorCodes": ["must.be.logged.in"]})
    ok = FakeResponse(200, json_data={"result": True})
    routes = {("POST", ADD_URL): [logged_out, ok], ("POST", LOGIN_URL): login_ok()}
    client, session = make_client(tmp_path, routes)
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", LOGIN_URL) == 1
    tokens = [c[2]["data"]["__csrf"] for c in session.calls if c[1] == ADD_URL]
    assert tokens[0] == "stale"
    assert tokens[1] != "stale"  # payload rebuilt with a fresh token


def test_second_logged_out_signal_is_auth_error(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    logged_out = FakeResponse(200, json_data={"result": False, "errorCodes": ["must.be.logged.in"]})
    routes = {("POST", ADD_URL): logged_out, ("POST", LOGIN_URL): login_ok()}
    client, session = make_client(tmp_path, routes)
    with pytest.raises(AuthError):
        client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 2
    assert session.count("POST", LOGIN_URL) == 1  # the single re-login of the expired session


def test_relogin_right_after_a_fresh_login_is_refused(tmp_path):
    logged_out = FakeResponse(200, json_data={"result": False, "errorCodes": ["must.be.logged.in"]})
    routes = {("POST", ADD_URL): logged_out, ("POST", LOGIN_URL): login_ok()}
    client, session = make_client(tmp_path, routes)
    with pytest.raises(BlockedError) as exc:
        client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert exc.value.exit_code == 6
    assert exc.value.details["retry_after_seconds"] > 0
    assert session.count("POST", LOGIN_URL) == 1
    assert session.count("POST", ADD_URL) == 1


def test_no_retry_without_explicit_signal(tmp_path):
    rejected = FakeResponse(200, json_data={"result": False, "messages": ["Nope"]})
    routes = {("POST", ADD_URL): rejected, ("POST", LOGIN_URL): login_ok()}
    client, session = make_client(tmp_path, routes)
    with pytest.raises(RejectedError):
        client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 1
    assert session.count("POST", LOGIN_URL) == 1


# --- movie lookup -------------------------------------------------------------------


def test_get_movie_by_slug_and_url(tmp_path):
    routes = {("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html"))}
    client, _ = make_client(tmp_path, routes)
    assert client.get_movie("seven-samurai").title == "Seven Samurai"
    assert client.get_movie(MOVIE_URL).slug == "seven-samurai"


def test_get_movie_unknown_slug_404(tmp_path):
    routes = {("GET", "https://letterboxd.com/film/nope/"): FakeResponse(404, "nf")}
    client, _ = make_client(tmp_path, routes)
    with pytest.raises(NotFoundError):
        client.get_movie("nope")


def test_get_movie_blocked(tmp_path):
    routes = {("GET", MOVIE_URL): FakeResponse(403, "blocked")}
    client, _ = make_client(tmp_path, routes)
    with pytest.raises(BlockedError):
        client.get_movie("seven-samurai")


def test_resolve_boxd_short_link(tmp_path):
    redirect = FakeResponse(302, headers={"location": "https://letterboxd.com/film/seven-samurai/"})
    client, session = make_client(tmp_path, {("GET", "https://boxd.it/2axi"): redirect})
    assert client.resolve_slug("https://boxd.it/2axi") == "seven-samurai"
    assert session.calls[-1][2]["allow_redirects"] is False


def test_resolve_boxd_without_redirect_404(tmp_path):
    client, _ = make_client(tmp_path, {("GET", "https://boxd.it/zzzz"): FakeResponse(404)})
    with pytest.raises(NotFoundError):
        client.resolve_slug("https://boxd.it/zzzz")


def test_resolve_slug_rejects_garbage(tmp_path):
    client, _ = make_client(tmp_path, {})
    with pytest.raises(UsageError):
        client.resolve_slug("Seven Samurai")


# --- CLI ----------------------------------------------------------------------------


def run_cli(args, client, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    with pytest.raises(SystemExit) as exc:
        main(args)
    return exc.value.code, capsys.readouterr()


def test_cli_movie_json(tmp_path, monkeypatch, capsys):
    routes = {("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html"))}
    client, _ = make_client(tmp_path, routes)
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    main(["movie", "seven-samurai"])
    body = json.loads(capsys.readouterr().out)
    assert body["status"] == "ok"
    assert body["movie"]["slug"] == "seven-samurai"
    assert "tmdb_id" not in body["movie"]
    main(["movie", "seven-samurai", "--tmdb"])
    assert json.loads(capsys.readouterr().out)["movie"]["tmdb_id"] == 346


def test_cli_movie_unknown_exit_4(tmp_path, monkeypatch, capsys):
    client, _ = make_client(
        tmp_path, {("GET", "https://letterboxd.com/film/nope/"): FakeResponse(404)}
    )
    code, out = run_cli(["movie", "nope"], client, monkeypatch, capsys)
    assert code == 4
    assert out.out == ""
    assert json.loads(out.err)["error"]["code"] == "not_found"


# --- redirects, logged-out detection, login schema, challenge pages -------------------


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_login_never_follows_redirects_and_rejects_them(tmp_path, status):
    redirect = FakeResponse(status, headers={"Location": "https://evil.example/collect"})
    client, session = make_client(tmp_path, {("POST", LOGIN_URL): redirect})
    with pytest.raises(UpstreamChangedError):
        client.login()
    post = [c for c in session.calls if c[0] == "POST"]
    assert len(post) == 1 and post[0][2]["allow_redirects"] is False
    assert not (tmp_path / "session.json").exists()


def test_write_posts_never_follow_redirects(tmp_path):
    redirect = FakeResponse(307, headers={"Location": "https://evil.example/collect"})
    client, session = make_client(
        tmp_path, {("POST", LOGIN_URL): login_ok(), ("POST", ADD_URL): redirect}
    )
    with pytest.raises(UpstreamChangedError):
        client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    writes = [c for c in session.calls if c[:2] == ("POST", ADD_URL)]
    assert len(writes) == 1 and writes[0][2]["allow_redirects"] is False


def test_write_redirected_to_login_counts_as_logged_out(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    redirect = FakeResponse(302, headers={"Location": "/user/login/"})
    client, session = make_client(
        tmp_path,
        {
            ("POST", LOGIN_URL): login_ok(),
            ("POST", ADD_URL): [redirect, FakeResponse(200, json_data={"result": True})],
        },
    )
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", LOGIN_URL) == 1  # the expired session's one re-login


@pytest.mark.parametrize(
    "body",
    [
        {"result": False, "errorCodes": "xmust.be.logged.in.y"},  # substring of a string
        {"result": True, "errorCodes": ["must.be.logged.in"]},  # a success is not a logout
        {"result": False, "errorCodes": {"must.be.logged.in": 1}},
    ],
)
def test_logged_out_detection_is_exact(body):
    from lbxd.letterboxd.session import is_logged_out_json

    assert is_logged_out_json(FakeResponse(200, json_data=body)) is False


def test_logged_out_detection_matches_listed_code_of_a_failure():
    from lbxd.letterboxd.session import is_logged_out_json

    body = {"result": False, "errorCodes": ["must.be.logged.in"]}
    assert is_logged_out_json(FakeResponse(200, json_data=body)) is True


def test_unrelated_matching_string_in_success_does_not_trigger_a_second_post(tmp_path):
    ok = FakeResponse(200, json_data={"result": True, "errorCodes": "must.be.logged.in"})
    client, session = make_client(
        tmp_path, {("POST", LOGIN_URL): login_ok(), ("POST", ADD_URL): ok}
    )
    client.post_json("/film/seven-samurai/add-to-watchlist/", lambda t: {"__csrf": t}, "add")
    assert session.count("POST", ADD_URL) == 1 and session.count("POST", LOGIN_URL) == 1


def test_login_response_without_result_is_upstream_changed(tmp_path):
    client, _ = make_client(
        tmp_path, {("POST", LOGIN_URL): FakeResponse(200, json_data={"messages": []})}
    )
    with pytest.raises(UpstreamChangedError) as exc:
        client.login()
    assert exc.value.exit_code == 5


CHALLENGE = "<html><title>Just a moment...</title></html>"


def test_challenge_page_for_tmdb_lookup_is_blocked_not_a_miss(tmp_path):
    url = "https://letterboxd.com/tmdb/346/"
    client, _ = make_client(tmp_path, {("GET", url): FakeResponse(200, CHALLENGE)})
    with pytest.raises(BlockedError):
        client.resolve_tmdb_id(346)


def test_challenge_page_for_short_link_is_blocked_not_not_found(tmp_path):
    client, _ = make_client(
        tmp_path, {("GET", "https://boxd.it/2axi"): FakeResponse(200, CHALLENGE)}
    )
    with pytest.raises(BlockedError):
        client.resolve_slug("https://boxd.it/2axi")


def test_challenge_page_for_movie_is_blocked(tmp_path):
    client, _ = make_client(tmp_path, {("GET", MOVIE_URL): FakeResponse(200, CHALLENGE)})
    with pytest.raises(BlockedError):
        client.get_movie("seven-samurai")


def test_cloudflare_script_on_normal_page_is_not_a_challenge(tmp_path):
    # Cloudflare injects this script into every real Letterboxd page; it must not
    # be mistaken for a challenge interstitial.
    page = load_fixture("movie_seven_samurai.html").replace(
        "</body>",
        '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></body>',
    )
    client, _ = make_client(tmp_path, {("GET", MOVIE_URL): FakeResponse(200, page)})
    assert client.get_movie("seven-samurai").tmdb_id == 346


def test_real_challenge_marker_is_blocked(tmp_path):
    page = "<html><script>window._cf_chl_opt={cType:'managed'};</script></html>"
    client, _ = make_client(tmp_path, {("GET", MOVIE_URL): FakeResponse(200, page)})
    with pytest.raises(BlockedError):
        client.get_movie("seven-samurai")


def test_cross_origin_redirect_does_not_forward_caller_headers(tmp_path):
    start = "https://letterboxd.com/film/seven-samurai/"
    other = "https://other.example/x"
    routes = {
        ("GET", start): FakeResponse(302, headers={"Location": other}),
        ("GET", other): FakeResponse(200, "<html></html>"),
    }
    client, session = make_client(tmp_path, routes)
    client._send("GET", start, kind="read", retry=False, headers={"Authorization": "secret"})
    first, second = [c for c in session.calls if c[1] in (start, other)]
    assert first[2]["headers"] == {"Authorization": "secret"}
    assert "headers" not in second[2]


def test_cf_mitigated_challenge_with_a_plain_body_is_a_throttle(tmp_path):
    challenge = FakeResponse(200, "<html>ok</html>", headers={"cf-mitigated": "challenge"})
    client, _ = make_client(tmp_path, {("GET", "https://letterboxd.com/film/ran/"): challenge})
    with pytest.raises(BlockedError):
        client.get("/film/ran/")


def test_write_answered_with_a_server_error_drops_the_watchlist_cache(tmp_path):
    from lbxd import listcache

    cache = listcache.ListCache(tmp_path, "watchlist")
    cache.store([{"slug": "x"}], complete=True, since=None, generation=0)
    client, _ = make_client(
        tmp_path,
        {
            ("POST", LOGIN_URL): login_ok(),
            ("GET", "https://letterboxd.com/film/seven-samurai/"): FakeResponse(
                200, load_fixture("movie_seven_samurai.html")
            ),
            ("POST", ADD_URL): FakeResponse(500, "oops"),
        },
    )
    with pytest.raises(Exception, match="HTTP 500"):
        client.watchlist_add("seven-samurai")
    assert cache.serve(1) is None


def test_missing_account_parents_are_private(tmp_path):
    from lbxd import filelock

    with filelock.locked(tmp_path / "accounts" / "a-1" / "lists" / "w.lock"):
        pass
    assert stat.S_IMODE((tmp_path / "accounts" / "a-1").stat().st_mode) == 0o700


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (["Full."], "Rejected: Full."),
        (["One.", "Two\n lines."], "Rejected: One. Two lines."),
        ([{"type": "Error", "code": "x", "title": "Bad date."}], "Rejected: Bad date."),
        ([{"type": "Error", "code": "no_title"}], "Rejected: no_title"),
        ("plain text", "Rejected: plain text"),
        ([], "Rejected"),
        (None, "Rejected"),
        ([{"type": "Error"}, 5, " "], "Rejected"),
    ],
)
def test_error_messages_carry_what_letterboxd_said(messages, expected):
    from lbxd.letterboxd.session import _with_reason

    assert _with_reason("Rejected", messages) == expected
