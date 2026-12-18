"""Letterboxd HTTP session: cookie cache, login, CSRF and response classification.

Session handling and login are ported from the original letterboxd_stats tool
(MIT, (c) 2024 mBaratta96); see LICENCE.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from curl_cffi import requests
from lxml import html as lxml_html

from lbx import config
from lbx.letterboxd.urls import BASE_URL, LOGIN_URL
from lbx.output import (
    AuthError,
    BlockedError,
    LbxError,
    NotFoundError,
    RejectedError,
    UpstreamChangedError,
)

CSRF_COOKIE = "com.xk72.webparts.csrf"
LOGGED_OUT_CODE = "must.be.logged.in"
IMPERSONATE = "firefox133"
SEARCH_IMPERSONATE = "chrome"  # plain/Firefox impersonation gets 403 on search
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Accept-Encoding": "gzip, deflate, br, zstd",
}
REDIRECTS = (301, 302, 303, 307, 308)
_LOGIN_PATHS = ("/user/login", "/sign-in")
_LOGIN_FORM_XPATH = (
    "//form[contains(@action, 'login.do')] | //input[@name='password']"
    " | //a[starts-with(@href, '/sign-in') or starts-with(@href, '/user/login')"
    " or starts-with(@href, 'https://letterboxd.com/sign-in')"
    " or starts-with(@href, 'https://letterboxd.com/user/login')]"
)


def _is_login_path(path: str) -> bool:
    """True for the login pages themselves; an ordinary page whose path merely
    contains "sign-in" (e.g. /film/sign-in/) is not one."""
    return any(path == p or path.startswith(p + "/") for p in _LOGIN_PATHS)


def new_session() -> Any:
    """Create the real HTTP session (curl_cffi, Firefox impersonation)."""
    session = requests.Session()
    session.impersonate = IMPERSONATE
    session.headers.update(HEADERS)
    return session


def classify_status(res: Any, *, what: str = "request") -> None:
    """Raise the matching LbxError for an HTTP error status (404 -> 4, 403/429 -> 6)."""
    code = res.status_code
    if code == 404:
        raise NotFoundError(f"Letterboxd returned 404 for {what}", {"status_code": code})
    if code in (403, 429):
        raise BlockedError(
            f"Letterboxd blocked or rate-limited the {what} (HTTP {code})", {"status_code": code}
        )
    if code >= 400:
        raise LbxError(f"Letterboxd returned HTTP {code} for {what}", {"status_code": code})


def redirect_location(res: Any) -> str | None:
    """The `Location` header of a response (None when absent)."""
    return res.headers.get("location") or res.headers.get("Location") or None


def reject_redirect(res: Any, what: str) -> None:
    """POSTs never follow redirects (a 307/308 would replay the body, credentials
    included, at the redirect target): an unexpected one means the endpoint changed."""
    if res.status_code in REDIRECTS:
        raise UpstreamChangedError(
            f"Letterboxd redirected the {what} request", {"status_code": res.status_code}
        )


def _json_body(res: Any, what: str) -> dict[str, Any]:
    try:
        body = res.json()
    except Exception as exc:
        raise UpstreamChangedError(
            f"Expected JSON from {what}", {"status_code": res.status_code}
        ) from exc
    if not isinstance(body, dict):
        raise UpstreamChangedError(f"Unexpected JSON shape from {what}")
    return body


def _logged_out_body(body: Any) -> bool:
    """The explicit logged-out answer of a JSON endpoint: an unsuccessful result whose
    `errorCodes` list contains the logged-out code (a bare string never matches)."""
    if not isinstance(body, dict) or body.get("result") is True:
        return False
    codes = body.get("errorCodes")
    return isinstance(codes, list) and LOGGED_OUT_CODE in codes


def is_logged_out_json(res: Any) -> bool:
    """Explicit logged-out signal of JSON write endpoints (a redirect to the login page
    counts: write requests never follow redirects)."""
    if res.status_code in REDIRECTS:
        return _is_login_path(urlparse(redirect_location(res) or "").path)
    try:
        return _logged_out_body(res.json())
    except Exception:
        return False


def page_logged_out(res: Any) -> bool:
    """Positive logged-out signal for an HTML page: a redirect to the login page or a
    final URL on the login page.

    Page markup is deliberately not inspected: every Letterboxd page embeds a sign-in
    form (`input.signin-field`) for signed-in visitors too, so markup would report a
    working session as logged out and force a re-login, which Letterboxd blocks.
    """
    if res.status_code in REDIRECTS:
        location = redirect_location(res) or ""
        return _is_login_path(urlparse(location).path)
    return _is_login_path(urlparse(str(getattr(res, "url", "") or "")).path)


def sidebar_logged_out(res: Any) -> bool:
    """Logged-out signal of the movie sidebar fragment: a login redirect, or the
    anonymous "Sign in to log, rate or review" panel in place of the user actions."""
    if page_logged_out(res):
        return True
    if res.status_code >= 400 or not res.text:
        return False
    try:
        return bool(lxml_html.fromstring(res.text).xpath("//*[contains(@class, 'panel-signin')]"))
    except Exception:
        return False


def _has_login_form(res: Any) -> bool:
    try:
        return bool(lxml_html.fromstring(res.text).xpath(_LOGIN_FORM_XPATH))
    except Exception:
        return False


def check_json_result(res: Any, what: str) -> dict[str, Any]:
    """Classify a JSON write response; return the body when `result` is truthy."""
    classify_status(res, what=what)
    reject_redirect(res, what)
    body = _json_body(res, what)
    if _logged_out_body(body):
        raise AuthError("Letterboxd session is not logged in", {"messages": body.get("messages")})
    if "result" not in body:
        raise UpstreamChangedError(f"Missing 'result' in response from {what}")
    if body["result"] is not True:
        raise RejectedError(
            f"Letterboxd rejected {what}",
            {"messages": body.get("messages") or [], "errorCodes": body.get("errorCodes") or []},
        )
    return body


def content_type(res: Any) -> str:
    return (res.headers.get("Content-Type") or res.headers.get("content-type") or "").lower()


def challenge_page(res: Any) -> bool:
    """A Cloudflare-style interstitial served with a success status.

    Do not match "challenge-platform": Cloudflare injects a
    /cdn-cgi/challenge-platform/ script into every normal Letterboxd page.
    """
    text = res.text if res.status_code < 400 else ""
    return "_cf_chl_opt" in text or "Just a moment..." in text


def reject_challenge(res: Any, what: str) -> None:
    """Raise BlockedError for an interstitial served with a success status, so it is
    never read as content (or cached as "not found")."""
    if challenge_page(res):
        raise BlockedError(f"Letterboxd served a challenge page for the {what}")


def export_logged_out(res: Any) -> bool:
    """Explicit logged-out signal of /data/export: a redirect or a login page, not a zip."""
    if res.status_code in REDIRECTS:
        return True
    if res.status_code >= 400 or "text/html" not in content_type(res):
        return False
    # an HTML page where a zip was expected: a login form there means logged out
    return not challenge_page(res) and (page_logged_out(res) or _has_login_form(res))


def _path_covers(cookie_path: str, request_path: str) -> bool:
    """RFC 6265 path match: the cookie path equals the request path or is a prefix of it
    ending at a path boundary."""
    if cookie_path == request_path or cookie_path == "/":
        return True
    return request_path.startswith(cookie_path.rstrip("/") + "/")


def _cached_records(data: Any) -> list[tuple[str, dict[str, Any]]] | None:
    """(name, record) pairs of a cached session file; None when it is unusable. The
    current format is `{"version": 2, "cookies": [{name, value, ...}]}`; the older
    `{name: record-or-value}` mapping still loads (a bare value is secure, scope unknown)."""
    if not isinstance(data, dict):
        return None
    records: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data.get("cookies"), list):
        for raw in data["cookies"]:
            if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
                return None
            if not isinstance(raw.get("value"), str):
                return None
            records.append((raw["name"], raw))
        return records
    if CSRF_COOKIE not in data:
        return None
    for name, raw in data.items():
        record = raw if isinstance(raw, dict) else {"value": raw, "secure": True}
        if not isinstance(record.get("value"), str):
            return None
        records.append((name, record))
    return records


class LetterboxdSession:
    """Login, CSRF, cookie cache and authenticated requests.

    `session` is injectable (tests pass a fake). Without credentials only public
    pages can be fetched.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        *,
        session: Any = None,
        account_dir: Path | None = None,
    ):
        self.username = username
        self._password = password
        self.session = session if session is not None else new_session()
        if account_dir is None and username:
            account_dir = config.account_dir(username)
        self._account_dir = account_dir
        self._warmed = False
        self._authed = False

    # session cache

    @property
    def account_path(self) -> Path | None:
        """The account's cache directory (None for an anonymous client)."""
        return self._account_dir

    @property
    def session_path(self) -> Path | None:
        return self._account_dir / "session.json" if self._account_dir else None

    def _load_cookies(self) -> bool:
        path = self.session_path
        if path is None or not path.is_file():
            return False
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return False
        loaded = _cached_records(data)
        if loaded is None:
            return False
        now = time.time()
        records = []
        for name, record in loaded:
            expires = record.get("expires")
            if isinstance(expires, int | float) and expires < now:
                continue  # expired while cached
            records.append((name, record))
        if not any(name == CSRF_COOKIE for name, _ in records):
            return False
        self.session.cookies.clear()
        for name, record in records:
            self._restore_cookie(name, record)
        self._warmed = True
        return True

    def _restore_cookie(self, name: str, record: dict[str, Any]) -> None:
        """Put one cached cookie back with its original domain, path, secure flag and expiry."""
        domain = record.get("domain") or "letterboxd.com"
        path = record.get("path") or "/"
        secure = bool(record.get("secure"))
        jar = getattr(self.session.cookies, "jar", None)
        if jar is None or not hasattr(jar, "set_cookie"):
            self.session.cookies.set(name, record["value"], domain=domain, path=path, secure=secure)
            return
        expires = record.get("expires")
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=record["value"],
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=bool(record.get("domain_specified")),
                domain_initial_dot=domain.startswith("."),
                path=path,
                path_specified=True,
                secure=secure,
                expires=int(expires) if isinstance(expires, int | float) else None,
                discard=not isinstance(expires, int | float),
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None} if record.get("httponly") else {},
            )
        )

    def _cookie_records(self) -> list[dict[str, Any]]:
        """Every cookie of the jar with its attributes (domain and path included, so
        same-named cookies of different scopes stay apart)."""
        jar = getattr(self.session.cookies, "jar", None)
        if jar is None or not hasattr(jar, "set_cookie"):
            return [
                {
                    "name": name,
                    "value": value,
                    "domain": "letterboxd.com",
                    "path": "/",
                    "secure": True,
                }
                for name, value in self.session.cookies.items()
            ]
        return [
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain or "",
                "domain_specified": cookie.domain_specified,
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
                "expires": cookie.expires,
                "httponly": cookie.has_nonstandard_attr("HttpOnly"),
            }
            for cookie in jar
            if cookie.value is not None
        ]

    def _save_cookies(self) -> None:
        path = self.session_path
        if path is None:
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # unique temp file per process: concurrent logins never share one
        fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps({"version": 2, "cookies": self._cookie_records()}))
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    # low level

    def _warm_up(self) -> None:
        if not self._warmed:
            res = self.session.get(BASE_URL)
            classify_status(res, what="session warm-up")
            self._warmed = True

    def _csrf_cookie(self, path: str = "/") -> str | None:
        """The CSRF cookie value for a request path: among the letterboxd.com cookies
        whose path covers it, the most specific (then the latest) one."""
        cookies = self.session.cookies
        jar = getattr(cookies, "jar", None)
        if jar is None or not hasattr(jar, "set_cookie"):
            return cookies.get(CSRF_COOKIE)
        best: tuple[int, str] | None = None
        for cookie in jar:
            if cookie.name != CSRF_COOKIE or not cookie.value:
                continue
            if not (cookie.domain or "").lstrip(".").endswith("letterboxd.com"):
                continue
            scope = cookie.path or "/"
            if not _path_covers(scope, path):
                continue
            if best is None or len(scope) >= best[0]:
                best = (len(scope), cookie.value)
        return best[1] if best else None

    def csrf(self, path: str = "/") -> str:
        self._warm_up()
        token = self._csrf_cookie(path)
        if not token:
            raise UpstreamChangedError("Letterboxd did not set a CSRF cookie")
        return token

    def get(self, path_or_url: str, **kwargs: Any) -> Any:
        """GET without any status classification (callers classify)."""
        self._warm_up()
        return self.session.get(urljoin(BASE_URL, path_or_url), **kwargs)

    # auth

    def login(self) -> None:
        """Log in with the configured credentials and cache the session cookies."""
        if not self.username or self._password is None:
            raise AuthError("Credentials are required to log in")
        self._warmed = False
        self.session.cookies.clear()
        payload = {
            "username": self.username,
            "password": self._password,
            "__csrf": self.csrf(urlparse(LOGIN_URL).path),
        }
        # never follow a redirect: it would replay the credentials at the target
        res = self.session.post(LOGIN_URL, data=payload, allow_redirects=False)
        classify_status(res, what="login")
        reject_redirect(res, "login")
        body = _json_body(res, "login")
        if "result" not in body:
            raise UpstreamChangedError("Missing 'result' in login response")
        if body["result"] != "success":
            raise AuthError("Letterboxd login failed", {"messages": body.get("messages") or []})
        self._authed = True
        self._save_cookies()

    def ensure_login(self) -> None:
        """Reuse cached session cookies when present, otherwise log in."""
        if self._authed:
            return
        if self._load_cookies():
            self._authed = True
            return
        self.login()

    def relogin(self) -> None:
        self._authed = False
        self.login()

    def authed_request(
        self,
        send: Callable[[str], Any],
        *,
        logged_out: Callable[[Any], bool],
        csrf_path: str = "/",
    ) -> Any:
        """Run `send(csrf_token)` with a session; after an explicit logged-out signal,
        log in again and retry exactly once with a freshly read CSRF token (the one
        scoped to `csrf_path`)."""
        self.ensure_login()
        res = send(self.csrf(csrf_path))
        if logged_out(res):
            self.relogin()
            res = send(self.csrf(csrf_path))
            if logged_out(res):
                raise AuthError("Letterboxd session is not logged in after re-login")
        return res

    def post_json(
        self, url: str, make_data: Callable[[str], dict[str, Any]], what: str
    ) -> dict[str, Any]:
        """POST a JSON write endpoint (payload rebuilt per attempt) and classify the result."""
        target = urljoin(BASE_URL, url)
        res = self.authed_request(
            # no redirects: they would replay the POST body at the target
            lambda token: self.session.post(target, data=make_data(token), allow_redirects=False),
            logged_out=is_logged_out_json,
            csrf_path=urlparse(target).path,
        )
        return check_json_result(res, what)
