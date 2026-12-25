import json

import pytest
from conftest import FakeResponse, FakeSession, load_fixture

from lbxd import cli
from lbxd.cli import main
from lbxd.letterboxd import (
    LetterboxdClient,
    parse_diary_page,
    parse_sidebar_movie_id,
    parse_sidebar_movie_lid,
)
from lbxd.letterboxd import client as client_module
from lbxd.output import (
    AuthError,
    BlockedError,
    RejectedError,
    UpstreamChangedError,
    UsageError,
)

MOVIE_URL = "https://letterboxd.com/film/seven-samurai/"
SIDEBAR_URL = (
    "https://letterboxd.com/csi/film/seven-samurai/sidebar-user-actions/?esiAllowUser=true"
)
SAVE_URL = "https://letterboxd.com/api/v0/production-log-entries"
LOGIN_URL = "https://letterboxd.com/user/login.do"
PAGE1 = "https://letterboxd.com/alice/diary/films/page/1/"
PAGE2 = "https://letterboxd.com/alice/diary/films/page/2/"
LAST_PAGE = (
    '<table class="diary-table"><tr class="diary-entry-row" data-viewing-id="100">'
    '<td class="col-daydate">'
    '<a href="/x/diary/films/for/2024/02/01/">1</a></td><td><div data-item-slug="solaris" '
    'data-item-full-display-name="Solaris (1972)"></div></td></tr></table>'
)


def json_response(name, status=200):
    return FakeResponse(status, json_data=json.loads(load_fixture(name)), headers=JSON_HEADERS)


JSON_HEADERS = {"Content-Type": "application/json;charset=UTF-8"}


def api_error(title, status=200):
    """A log-entry API answer carrying an Error message (how the page sees a failed save)."""
    body = {"messages": [{"type": "Error", "code": "x", "title": title}]}
    return FakeResponse(status, json_data=body, headers=JSON_HEADERS)


def make_client(tmp_path, extra=None):
    routes = {
        ("GET", MOVIE_URL): FakeResponse(200, load_fixture("movie_seven_samurai.html")),
        ("POST", LOGIN_URL): json_response("login_success.json"),
        ("GET", SIDEBAR_URL): FakeResponse(200, load_fixture("sidebar_user_actions.html")),
        ("POST", SAVE_URL): json_response("save_diary_ok.json"),
    }
    routes.update(extra or {})
    session = FakeSession(routes)
    return LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path), session


def save_call(session):
    return [c for c in session.calls if c[:2] == ("POST", SAVE_URL)][-1][2]


def save_payload(session):
    return save_call(session)["json"]


# --- parsing ---------------------------------------------------------------------


def test_parse_diary_page():
    entries, has_next = parse_diary_page(load_fixture("diary_page1.html"))
    assert has_next is True
    assert [e.movie.slug for e in entries] == ["seven-samurai", "ran", "stalker"]
    assert [e.entry_id for e in entries] == ["103", "102", "101"]
    first, second, third = entries
    assert first.watched_on == "2024-05-12" and first.rating == 4.5
    assert first.liked is True and first.rewatch is False
    assert (first.movie.title, first.movie.year, first.movie.short_id) == (
        "Seven Samurai",
        1954,
        "2axi",
    )
    assert second.rating == 4.0 and second.liked is False and second.rewatch is True
    assert third.rating is None
    assert first.to_dict()["watched_on"] == "2024-05-12"


def test_parse_diary_real_public_page():
    """Sanitized capture of a current public diary page (col-daydate, col-rating, col-like)."""
    entries, has_next = parse_diary_page(load_fixture("diary_public_page1.html"))
    assert has_next is True
    assert [(e.movie.slug, e.watched_on, e.rating, e.liked, e.rewatch) for e in entries] == [
        ("dune-part-two", "2026-12-16", 4.5, True, True),
        ("naza", "2026-12-15", None, False, False),
        ("the-debut-2026", "2026-12-15", 4.0, True, False),
        ("rocky-ii", "2026-12-04", 3.0, False, False),
        ("being-heumann", "2026-11-17", 3.0, False, False),
    ]
    assert entries[0].movie.short_id == "pUfA" and entries[0].movie.letterboxd_id == "617443"


def test_parse_diary_markup_changed():
    with pytest.raises(UpstreamChangedError):
        parse_diary_page("<html><body><p>hi</p></body></html>")


@pytest.mark.parametrize("attribute", ["", 'data-viewing-id=""', 'data-viewing-id="x"'])
def test_parse_diary_entry_without_an_id(attribute):
    page = load_fixture("diary_page1.html").replace('data-viewing-id="102"', attribute)
    with pytest.raises(UpstreamChangedError, match="without an id"):
        parse_diary_page(page)


def test_parse_diary_empty_table_ok():
    assert parse_diary_page('<table class="diary-table"></table>') == ([], False)


def test_parse_sidebar_movie_id():
    assert parse_sidebar_movie_id(load_fixture("sidebar_user_actions.html")) == "51716"
    assert parse_sidebar_movie_id("<div>signed out</div>") is None


# --- list ------------------------------------------------------------------------


def test_list_paginates(tmp_path):
    client, session = make_client(
        tmp_path,
        {
            ("GET", PAGE1): FakeResponse(200, load_fixture("diary_page1.html")),
            ("GET", PAGE2): FakeResponse(200, LAST_PAGE),
        },
    )
    entries = client.diary_list()
    assert [e.movie.slug for e in entries] == ["seven-samurai", "ran", "stalker", "solaris"]
    assert session.count("GET", PAGE2) == 1


def test_list_since_cutoff_stops_paging(tmp_path):
    client, session = make_client(
        tmp_path, {("GET", PAGE1): FakeResponse(200, load_fixture("diary_page1.html"))}
    )
    entries = client.diary_list(since="2024-04-30")
    assert [e.movie.slug for e in entries] == ["seven-samurai", "ran"]
    assert session.count("GET", PAGE2) == 0


def test_list_limit(tmp_path):
    client, _ = make_client(
        tmp_path, {("GET", PAGE1): FakeResponse(200, load_fixture("diary_page1.html"))}
    )
    assert len(client.diary_list(limit=1)) == 1


def test_list_since_equal_date_is_included_and_limit_applies(tmp_path):
    client, _ = make_client(
        tmp_path, {("GET", PAGE1): FakeResponse(200, load_fixture("diary_page1.html"))}
    )
    assert [e.watched_on for e in client.diary_list(since="2024-04-30")] == [
        "2024-05-12",
        "2024-04-30",
    ]
    assert len(client.diary_list(since="2024-04-30", limit=1)) == 1


def test_list_since_cutoff_on_second_page(tmp_path):
    client, session = make_client(
        tmp_path,
        {
            ("GET", PAGE1): FakeResponse(200, load_fixture("diary_page1.html")),
            ("GET", PAGE2): FakeResponse(200, LAST_PAGE),
        },
    )
    entries = client.diary_list(since="2024-02-01")
    assert entries[-1].movie.slug == "solaris"
    assert session.count("GET", PAGE2) == 1


def test_list_stale_session_relogs_in_once_and_retries(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    to_login = FakeResponse(302, headers={"location": "https://letterboxd.com/sign-in/"})
    client, session = make_client(
        tmp_path,
        {("GET", PAGE1): [to_login, FakeResponse(200, load_fixture("diary_page1.html"))]},
    )
    assert len(client.diary_list(limit=1)) == 1
    assert session.count("POST", LOGIN_URL) == 1
    assert session.count("GET", PAGE1) == 2


def test_list_embedded_signin_form_is_not_a_logout(tmp_path):
    # every real Letterboxd page embeds a sign-in form, signed in or not; it must not
    # trigger a re-login (repeated logins get blocked by Letterboxd)
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    page = load_fixture("diary_page1.html").replace(
        "</body>", '<input type="password" name="password" class="field signin-field"></body>'
    )
    client, session = make_client(tmp_path, {("GET", PAGE1): FakeResponse(200, page)})
    assert len(client.diary_list(limit=1)) == 1
    assert session.count("POST", LOGIN_URL) == 0


def test_list_markup_change_is_not_a_logout(tmp_path):
    client, session = make_client(
        tmp_path, {("GET", PAGE1): FakeResponse(200, "<html><body>new</body></html>")}
    )
    with pytest.raises(UpstreamChangedError):
        client.diary_list()
    assert session.count("POST", LOGIN_URL) == 1  # initial login only


def test_list_invalid_since(tmp_path):
    client, _ = make_client(tmp_path)
    with pytest.raises(UsageError):
        client.diary_list(since="05/2024")


def test_list_requires_credentials():
    with pytest.raises(AuthError):
        LetterboxdClient(session=FakeSession()).diary_list()


# --- add -------------------------------------------------------------------------


def test_add_payload_all_options(tmp_path):
    client, session = make_client(tmp_path)
    entry = client.diary_add("seven-samurai", "2024-05-12", 3.5, True, True)
    # mirrors the page client's _composeCreateLogEntryRequest (movie LID from the sidebar)
    assert save_payload(session) == {
        "productionId": "2axi",
        "diaryDetails": {"diaryDate": "2024-05-12", "rewatch": True},
        "tags": [],
        "like": True,
        "rating": 3.5,
    }
    headers = save_call(session)["headers"]
    assert headers["X-CSRF-TOKEN"] == session.cookies["com.xk72.webparts.csrf"]
    assert headers["Content-Type"].startswith("application/json")
    assert (entry.watched_on, entry.rating, entry.liked, entry.rewatch) == (
        "2024-05-12",
        3.5,
        True,
        True,
    )


def test_add_defaults_date_to_today_and_no_rating(tmp_path, monkeypatch):
    monkeypatch.setattr(client_module, "_today", lambda: "2030-01-02")
    client, session = make_client(tmp_path)
    entry = client.diary_add("seven-samurai")
    payload = save_payload(session)
    assert payload["diaryDetails"] == {"diaryDate": "2030-01-02", "rewatch": False}
    assert "rating" not in payload and payload["like"] is False
    assert entry.rating is None and entry.watched_on == "2030-01-02"


def test_add_explicit_zero_rating_is_kept(tmp_path):
    client, session = make_client(tmp_path)
    entry = client.diary_add("seven-samurai", rating=0.0)
    # the page client sends no rating for 0 (`ratingOutOf5 || undefined`)
    assert "rating" not in save_payload(session) and entry.rating == 0.0


@pytest.mark.parametrize("rating", [-0.5, 5.5, 3.3])
def test_add_invalid_rating(tmp_path, rating):
    client, session = make_client(tmp_path)
    with pytest.raises(UsageError):
        client.diary_add("seven-samurai", rating=rating)
    assert session.count("POST", SAVE_URL) == 0


@pytest.mark.parametrize("date", ["2024-13-45", "", "2024-2-1", "2024-02-1", " 2024-02-01"])
def test_add_invalid_date(tmp_path, date):
    client, session = make_client(tmp_path)
    with pytest.raises(UsageError):
        client.diary_add("seven-samurai", date=date)
    assert session.count("POST", SAVE_URL) == 0


def test_list_since_rejects_unpadded_date(tmp_path):
    client, _ = make_client(tmp_path)
    with pytest.raises(UsageError):
        client.diary_list(since="2024-2-1")


@pytest.mark.parametrize("rating", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_rating_error_is_strict_json(tmp_path, rating):
    client, _ = make_client(tmp_path)
    with pytest.raises(UsageError) as exc:
        client.diary_add("seven-samurai", rating=rating)
    json.dumps(exc.value.to_payload(), allow_nan=False)


def test_cache_invalidation_failure_does_not_hide_a_saved_entry(tmp_path, monkeypatch):
    client, session = make_client(tmp_path)

    def boom(_account_dir):
        raise OSError("read-only cache")

    monkeypatch.setattr(client_module.export, "mark_stale", boom)
    entry = client.diary_add("seven-samurai")
    assert entry.movie.slug == "seven-samurai"
    assert session.count("POST", SAVE_URL) == 1


def test_add_rejection_exit_7(tmp_path):
    client, _ = make_client(tmp_path, {("POST", SAVE_URL): api_error("No.")})
    with pytest.raises(RejectedError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.exit_code == 7
    assert exc.value.message.endswith(": No.")


def test_add_api_400_is_rejected_with_messages(tmp_path):
    client, _ = make_client(tmp_path, {("POST", SAVE_URL): api_error("Bad date.", status=400)})
    with pytest.raises(RejectedError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.details["status_code"] == 400


SIGNED_OUT = (
    '<li class="panel-signin"> <a href="/sign-in/" class="signin-text-link">'
    "Sign in to log, rate or review</a> </li>"
)


def test_add_sidebar_without_form_is_upstream_changed_not_auth(tmp_path):
    client, session = make_client(
        tmp_path, {("GET", SIDEBAR_URL): FakeResponse(200, "<div>new markup</div>")}
    )
    with pytest.raises(UpstreamChangedError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.exit_code == 5
    assert session.count("POST", LOGIN_URL) == 1  # no re-login for a markup change
    assert session.count("POST", SAVE_URL) == 0


def test_add_sidebar_logged_out_after_relogin_is_auth_error(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(tmp_path, {("GET", SIDEBAR_URL): FakeResponse(200, SIGNED_OUT)})
    with pytest.raises(AuthError):
        client.diary_add("seven-samurai")
    assert session.count("POST", LOGIN_URL) == 1  # the expired cached session: one re-login
    assert session.count("POST", SAVE_URL) == 0


def test_add_relogin_right_after_a_fresh_login_is_refused(tmp_path):
    client, session = make_client(tmp_path, {("GET", SIDEBAR_URL): FakeResponse(200, SIGNED_OUT)})
    with pytest.raises(BlockedError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.exit_code == 6
    assert exc.value.details["retry_after_seconds"] > 0
    assert session.count("POST", LOGIN_URL) == 1  # no second login
    assert session.count("POST", SAVE_URL) == 0


def test_add_expired_session_relogs_in_once(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(
        tmp_path,
        {
            ("GET", SIDEBAR_URL): [
                FakeResponse(200, SIGNED_OUT),
                FakeResponse(200, load_fixture("sidebar_user_actions.html")),
            ]
        },
    )
    client.diary_add("seven-samurai")
    assert session.count("POST", LOGIN_URL) == 1
    assert session.count("POST", SAVE_URL) == 1


def test_add_expired_on_save_retries_with_new_csrf(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"com.xk72.webparts.csrf": "old"}))
    client, session = make_client(
        tmp_path,
        {
            ("POST", SAVE_URL): [
                FakeResponse(401, "", headers=JSON_HEADERS),
                json_response("save_diary_ok.json"),
            ]
        },
    )
    client.diary_add("seven-samurai")
    posts = [c[2]["headers"]["X-CSRF-TOKEN"] for c in session.calls if c[:2] == ("POST", SAVE_URL)]
    assert len(posts) == 2 and posts[0] != posts[1]


def test_add_marks_export_stale(tmp_path):
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    meta = export_dir / "meta.json"
    meta.write_text(json.dumps({"downloaded_at": "2026-01-01T00:00:00Z"}))
    client, _ = make_client(tmp_path)
    client.diary_add("seven-samurai")
    assert json.loads(meta.read_text())["stale"] is True


def test_failed_add_leaves_export_fresh(tmp_path):
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    meta = export_dir / "meta.json"
    meta.write_text(json.dumps({"downloaded_at": "2026-01-01T00:00:00Z"}))
    client, _ = make_client(tmp_path, {("POST", SAVE_URL): api_error("No.")})
    with pytest.raises(RejectedError):
        client.diary_add("seven-samurai")
    assert "stale" not in json.loads(meta.read_text())


def test_synthetic_fixture_is_marked():
    assert json.loads(load_fixture("save_diary_ok.json"))["_synthetic"] is True


# --- CLI -------------------------------------------------------------------------


def _patch(monkeypatch, client):
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)


def test_cli_list(monkeypatch, tmp_path, capsys):
    client, _ = make_client(
        tmp_path, {("GET", PAGE1): FakeResponse(200, load_fixture("diary_page1.html"))}
    )
    _patch(monkeypatch, client)
    main(["diary", "list", "--since", "2024-05-01", "--page-size", "5"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["entries"][0]["movie"]["slug"] == "seven-samurai"
    assert out["entries"][0]["rating"] == 4.5 and len(out["entries"]) == 1


def test_cli_add(monkeypatch, tmp_path, capsys):
    client, session = make_client(tmp_path)
    _patch(monkeypatch, client)
    main(["diary", "add", "seven-samurai", "--date", "2024-05-12", "--rating", "4.5", "--liked"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["movie"]["slug"] == "seven-samurai"
    assert (out["watched_on"], out["rating"], out["liked"], out["rewatch"]) == (
        "2024-05-12",
        4.5,
        True,
        False,
    )
    assert save_payload(session)["rating"] == 4.5


@pytest.mark.parametrize(
    "args",
    [
        ["--date", "yesterday"],
        ["--rating", "5.5"],
        ["--rating", "3.3"],
        ["--rating", "abc"],
    ],
)
def test_cli_validation_exit_2(monkeypatch, tmp_path, capsys, args):
    client, session = make_client(tmp_path)
    _patch(monkeypatch, client)
    with pytest.raises(SystemExit) as exc:
        main(["diary", "add", "seven-samurai", *args])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["status"] == "error"
    assert session.count("POST", SAVE_URL) == 0


def test_cli_rejection_exit_7(monkeypatch, tmp_path, capsys):
    client, _ = make_client(tmp_path, {("POST", SAVE_URL): api_error("x")})
    _patch(monkeypatch, client)
    with pytest.raises(SystemExit) as exc:
        main(["diary", "add", "seven-samurai"])
    assert exc.value.code == 7


# --- write safety --------------------------------------------------------------------


@pytest.mark.parametrize(
    "uid", ["film:99999", "list:51716", "film:abc", "film:51716:x", "51716", "film:"]
)
def test_add_with_mismatched_or_malformed_sidebar_uid_never_writes(tmp_path, uid):
    sidebar = load_fixture("sidebar_user_actions.html").replace("film:51716", uid)
    client, session = make_client(tmp_path, {("GET", SIDEBAR_URL): FakeResponse(200, sidebar)})
    with pytest.raises(UpstreamChangedError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.exit_code == 5
    assert session.count("POST", SAVE_URL) == 0


def test_parse_sidebar_movie_id_only_accepts_film_uids():
    assert parse_sidebar_movie_id(load_fixture("sidebar_user_actions.html")) == "51716"
    for bad in ("list:12", "film:x1", "film:", "12"):
        html = f'<form id="frm-sidebar-rating" data-rateable-uid="{bad}"></form>'
        assert parse_sidebar_movie_id(html) is None


def test_timeout_after_submitting_is_not_a_retryable_exit_6(tmp_path, monkeypatch):
    from curl_cffi.requests.exceptions import Timeout

    from lbxd.output import UnknownOutcomeError

    def timeout(_session):
        raise Timeout("Operation timed out for https://letterboxd.com/s/save-diary-entry")

    client, session = make_client(tmp_path, {("POST", SAVE_URL): timeout})
    with pytest.raises(UnknownOutcomeError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.exit_code == 1 and exc.value.code == "unknown_outcome"
    assert "lbxd diary list --refresh" in exc.value.message
    assert "letterboxd.com/s/" not in json.dumps(exc.value.to_payload())
    assert session.count("POST", SAVE_URL) == 1  # no automatic retry


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error_after_submitting_is_an_unknown_outcome(tmp_path, status):
    from lbxd.output import UnknownOutcomeError

    client, session = make_client(tmp_path, {("POST", SAVE_URL): FakeResponse(status, "oops")})
    with pytest.raises(UnknownOutcomeError) as exc:
        client.diary_add("seven-samurai")
    assert exc.value.exit_code == 1 and exc.value.code == "unknown_outcome"
    assert f"HTTP {status}" in exc.value.message
    assert "lbxd diary list --refresh" in exc.value.message
    assert session.count("POST", SAVE_URL) == 1  # no automatic retry


@pytest.mark.parametrize(
    "answer",
    [
        FakeResponse(200, "<html></html>"),
        FakeResponse(200, "<html>ok</html>", headers={"Content-Type": "text/html"}),
        FakeResponse(200, "{not json", headers={"Content-Type": "application/json"}),
        FakeResponse(200, "[]", headers={"Content-Type": "application/json"}),
    ],
)
def test_unreadable_success_after_submitting_is_an_unknown_outcome(tmp_path, answer):
    from lbxd.output import UnknownOutcomeError

    client, session = make_client(tmp_path, {("POST", SAVE_URL): answer})
    with pytest.raises(UnknownOutcomeError) as exc:
        client.diary_add("seven-samurai")
    assert "lbxd diary list --refresh" in exc.value.message
    assert session.count("POST", SAVE_URL) == 1  # no automatic retry


def test_throttled_503_on_add_stays_blocked(tmp_path):
    challenge = FakeResponse(503, "", headers={"cf-mitigated": "challenge"})
    client, session = make_client(tmp_path, {("POST", SAVE_URL): challenge})
    with pytest.raises(BlockedError):
        client.diary_add("seven-samurai")
    assert session.count("POST", SAVE_URL) == 1


def test_cli_timeout_after_submitting_exits_1_with_unknown_outcome(monkeypatch, tmp_path, capsys):
    from curl_cffi.requests.exceptions import Timeout

    def timeout(_session):
        raise Timeout("slow")

    client, _ = make_client(tmp_path, {("POST", SAVE_URL): timeout})
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    with pytest.raises(SystemExit) as exc:
        main(["diary", "add", "seven-samurai"])
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "unknown_outcome"


def test_sidebar_lid_is_parsed():
    html = load_fixture("sidebar_user_actions.html")
    assert parse_sidebar_movie_lid(html, "51716") == "2axi"


@pytest.mark.parametrize(
    "identifier",
    [
        '{"lid": "2axi", "uid": "show:1"}',
        '{"uid": "film:51716"}',
        '{"lid": "../x", "uid": "film:51716"}',
        "not json",
    ],
)
def test_sidebar_lid_rejects_non_film_or_bad_values(identifier):
    html = f"<div data-rateable-identifier='{identifier}'></div>"
    assert parse_sidebar_movie_lid(html, "51716") is None


def test_sidebar_lid_of_another_movie_is_never_used():
    html = (
        """<div data-rateable-identifier='{"uid": "film:51716"}'></div>"""
        """<div data-rateable-identifier='{"lid": "zzzz", "uid": "film:9"}'></div>"""
    )
    assert parse_sidebar_movie_lid(html, "51716") is None
    assert parse_sidebar_movie_lid(html, "9") == "zzzz"


def test_add_without_lid_is_upstream_changed_and_never_posts(tmp_path):
    html = load_fixture("sidebar_user_actions.html").replace("2axi", "")
    client, session = make_client(tmp_path, {("GET", SIDEBAR_URL): FakeResponse(200, html)})
    with pytest.raises(UpstreamChangedError):
        client.diary_add("seven-samurai")
    assert session.count("POST", SAVE_URL) == 0
