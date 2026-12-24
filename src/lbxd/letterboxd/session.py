"""Letterboxd HTTP session: cookie cache, login, CSRF and response classification.

Session handling and login are ported from the original letterboxd_stats tool
(MIT, (c) 2024 mBaratta96); see LICENCE.
"""

from __future__ import annotations

import contextlib
import json
import math
import time
from collections.abc import Callable
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException, Timeout
from lxml import html as lxml_html

from lbxd import config, filelock
from lbxd.letterboxd.pacing import Budget, Kind, Pacer, parse_retry_after
from lbxd.letterboxd.urls import BASE_URL, LOGIN_URL
from lbxd.output import (
    AuthError,
    BlockedError,
    LbxdError,
    NotFoundError,
    RejectedError,
    UnknownOutcomeError,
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
# A cache or pacer file that cannot be read or written is never fatal after a request succeeded.
BEST_EFFORT = (OSError, LbxdError)
REDIRECTS = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 10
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


def default_pacer() -> Pacer:
    """The pacer shared by every `lbxd` process on this machine (patched in tests)."""
    return Pacer(config.cache_dir())


def cooldown_details() -> dict[str, int]:
    """`retry_after_seconds` while a shared throttle cooldown is active, else nothing."""
    try:
        pacer = default_pacer()
        if pacer.cooldown_remaining() <= 0:
            return {}
        # the bucket refills only after the cooldown: the earliest request waits for both
        left = pacer.retry_after("read")
    except (OSError, LbxdError):  # a local state problem must not hide the real error
        return {}
    return {"retry_after_seconds": max(1, math.ceil(left))}


def new_session() -> Any:
    """Create the real HTTP session (curl_cffi, Firefox impersonation)."""
    session = requests.Session()
    session.impersonate = IMPERSONATE
    session.headers.update(HEADERS)
    return session


def classify_status(res: Any, *, what: str = "request") -> None:
    """Raise the matching LbxdError for an HTTP error status (404 -> 4, 403/429 -> 6)."""
    code = res.status_code
    if code == 404:
        raise NotFoundError(f"Letterboxd returned 404 for {what}", {"status_code": code})
    if code in (403, 429):
        raise BlockedError(
            f"Letterboxd blocked or rate-limited the {what} (HTTP {code})", {"status_code": code}
        )
    if code >= 400:
        raise LbxdError(f"Letterboxd returned HTTP {code} for {what}", {"status_code": code})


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


def _with_reason(text: str, messages: Any) -> str:
    """`text` followed by what Letterboxd said. Its messages are strings (form endpoints) or
    objects with a `title` (site API)."""
    said = []
    for item in messages if isinstance(messages, list) else [messages]:
        value = item.get("title") or item.get("code") if isinstance(item, dict) else item
        if isinstance(value, str) and value.strip():
            said.append(" ".join(value.split()))
    return f"{text}: {' '.join(said)}" if said else text


def check_json_result(res: Any, what: str) -> dict[str, Any]:
    """Classify a JSON write response; return the body when `result` is truthy."""
    classify_status(res, what=what)
    reject_redirect(res, what)
    body = _json_body(res, what)
    if _logged_out_body(body):
        raise AuthError("Letterboxd session is not logged in")
    if "result" not in body:
        raise UpstreamChangedError(f"Missing 'result' in response from {what}")
    if body["result"] is not True:
        raise RejectedError(
            _with_reason(f"Letterboxd rejected {what}", body.get("messages")),
            {"errorCodes": body.get("errorCodes") or []},
        )
    return body


API_PREFIX = "/api/v0"  # the site's own JSON API (the browser's `window.baseURL + "/api/v0"`)


def is_logged_out_api(res: Any) -> bool:
    """Explicit logged-out signal of the site API: 401 (the browser client's
    `unauthorized`), or a redirect to the login page."""
    if res.status_code == 401:
        return True
    if res.status_code in REDIRECTS:
        return _is_login_path(urlparse(redirect_location(res) or "").path)
    return False


def _api_messages(body: dict[str, Any]) -> list[Any]:
    messages = body.get("messages")
    return messages if isinstance(messages, list) else []


def check_api_result(res: Any, what: str) -> dict[str, Any]:
    """Classify a site-API write response and return its JSON body.

    The browser client accepts 200, 400 and 404 JSON answers; a 200 can still carry
    `messages` of type `Error`, which the page treats as a failed save. A server error or
    an unreadable success does not tell whether the write was applied."""
    reject_redirect(res, what)
    is_json = content_type(res).startswith("application/json")
    if res.status_code in (400, 404) and is_json:
        body = _json_body(res, what)
        raise RejectedError(
            _with_reason(f"Letterboxd rejected {what}", _api_messages(body)),
            {"status_code": res.status_code},
        )
    if res.status_code >= 500:
        raise UnknownOutcomeError(
            f"Letterboxd returned HTTP {res.status_code}", {"status_code": res.status_code}
        )
    classify_status(res, what=what)
    try:
        if not is_json:
            raise UpstreamChangedError(f"Expected JSON from {what}")
        body = _json_body(res, what)
    except UpstreamChangedError as exc:
        raise UnknownOutcomeError(
            f"Letterboxd answered HTTP {res.status_code} but the answer is unreadable",
            {"status_code": res.status_code},
        ) from exc
    messages = _api_messages(body)
    if any(isinstance(m, dict) and m.get("type") == "Error" for m in messages):
        raise RejectedError(_with_reason(f"Letterboxd rejected {what}", messages))
    return body


def content_type(res: Any) -> str:
    return (res.headers.get("Content-Type") or res.headers.get("content-type") or "").lower()


def _header(res: Any, name: str) -> str | None:
    return res.headers.get(name) or res.headers.get(name.lower()) or None


# curl codes for a peer that hung up
CURLE_GOT_NOTHING = 52  # the server closed the connection without a reply
CURLE_SEND_ERROR = 55
CURLE_RECV_ERROR = 56  # connection reset by peer
_RESET_CODES = (CURLE_GOT_NOTHING, CURLE_SEND_ERROR, CURLE_RECV_ERROR)


def _counts_as_throttle(exc: RequestException) -> bool:
    """Timeouts and connection resets look like Cloudflare dropping a client; DNS, TLS,
    proxy and refused-connection failures are local and start no shared cooldown."""
    return isinstance(exc, Timeout) or getattr(exc, "code", None) in _RESET_CODES


_BLOCK_MARKERS = ("_cf_chl_opt", "just a moment...", "cf-error-details", "attention required")


def _blocked_403(res: Any) -> bool:
    """A 403 that is Cloudflare blocking (challenge or block page, `cf-mitigated`,
    `Retry-After`), not Letterboxd refusing one resource (e.g. a private profile)."""
    if _header(res, "cf-mitigated") or _header(res, "Retry-After"):
        return True
    try:
        text = (res.text or "").lower()
    except (ValueError, LookupError):  # undecodable body or unknown charset
        return False
    return any(marker in text for marker in _BLOCK_MARKERS)


def throttle_signal(res: Any) -> bool:
    """True when the response is Cloudflare pushing back: 429, a blocked 403, a 503 that
    carries `cf-mitigated` or `Retry-After`, or a challenge page (also one served with a
    success status). Binary and JSON bodies are never challenges."""
    if res.status_code == 429:
        return True
    if res.status_code in (403, 503):
        # a 503 is Cloudflare's challenge or "come back later" (headers or block-page body)
        return _blocked_403(res)
    mime = content_type(res)
    if "application/zip" in mime or "application/json" in mime:
        return False
    return challenge_page(res)


def challenge_page(res: Any) -> bool:
    """A Cloudflare-style interstitial served with a success status.

    Do not match "challenge-platform": Cloudflare injects a
    /cdn-cgi/challenge-platform/ script into every normal Letterboxd page.
    """
    if (_header(res, "cf-mitigated") or "").lower() == "challenge":
        return True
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
        pacer: Pacer | None = None,
        budget: Budget | None = None,
    ):
        self.username = username
        self._password = password
        self.session = session if session is not None else new_session()
        if account_dir is None and username:
            account_dir = config.account_dir(username)
        self._account_dir = account_dir
        self.pacer = pacer if pacer is not None else default_pacer()
        self.budget = budget if budget is not None else Budget(config.max_wait())
        self._warmed = False
        self._authed = False
        self._stamp: tuple[int, int] | None = None  # session file as this process last saw it
        self.write_sent = False  # a write request left this process (its outcome may be unknown)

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
        stamp = self._file_stamp()  # before reading: a later replacement then shows up as a change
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
        self._stamp = stamp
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

    def _file_stamp(self) -> tuple[int, int] | None:
        """(mtime, size) of the cached session file, None when there is none."""
        path = self.session_path
        try:
            stat = path.stat() if path is not None else None
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size) if stat is not None else None

    def _save_cookies(self) -> None:
        path = self.session_path
        if path is None:
            return
        # unique 0600 temp file per process: concurrent logins never share one
        filelock.atomic_write(path, json.dumps({"version": 2, "cookies": self._cookie_records()}))
        self._stamp = self._file_stamp()

    def _save_rotated_cookies(self) -> None:
        """Re-save cookies a response rotated, unless another process replaced the cached
        session since this one loaded or saved it (a delayed response must not overwrite a
        fresher login with older cookies)."""
        path = self.session_path
        if path is None:
            return
        with filelock.locked(path.with_name("session.lock")):
            if self._file_stamp() == self._stamp:
                self._save_cookies()

    # low level

    @property
    def _account_key(self) -> str | None:
        """The pacer's account key: the account directory name, never the username."""
        return self._account_dir.name if self._account_dir else None

    def _call(self, method: str, url: str, kwargs: dict[str, Any]) -> Any:
        return getattr(self.session, method.lower())(url, allow_redirects=False, **kwargs)

    def _roundtrip(
        self, method: str, url: str, kind: Kind, relogin: bool, follow: bool, kwargs: dict[str, Any]
    ) -> Any:
        """One paced request; GET redirects are followed hop by hop, each hop paced."""
        self.pacer.acquire(kind, budget=self.budget, account=self._account_key, relogin=relogin)
        if kind == "write":
            self.write_sent = True
        res = self._call(method, url, kwargs)
        hop_kwargs = kwargs
        hops = 0
        while follow and res.status_code in REDIRECTS:
            location = redirect_location(res)
            if not location:
                break
            target = urljoin(url, location)
            if urlparse(target).scheme not in ("http", "https"):
                raise UpstreamChangedError("Letterboxd redirected to an unsupported address")
            if _is_login_path(urlparse(target).path):
                break  # the logged-out signal: callers read the redirect itself
            if hops >= MAX_REDIRECTS:
                # a loop would drain the pacer for nothing; not a throttle signal either
                raise UpstreamChangedError("Letterboxd redirected the request too many times")
            self.pacer.acquire("read", budget=self.budget, account=self._account_key)
            if urlparse(target).netloc != urlparse(url).netloc:
                # never hand caller-supplied credentials to another origin
                hop_kwargs = {
                    k: v for k, v in hop_kwargs.items() if k not in ("headers", "cookies", "auth")
                }
            res = self._call("GET", target, hop_kwargs)
            url = target
            hops += 1
        return res

    def _report(self, signal: bool, retry_after: float | None = None) -> None:
        if signal:
            self.pacer.report(True, retry_after)
            return
        # the request already succeeded (a write may be applied): a local pacer failure
        # must not turn it into an error, and a retry would repeat the write
        with contextlib.suppress(*BEST_EFFORT):
            self.pacer.report(False)

    def _send(
        self,
        method: str,
        url: str,
        *,
        kind: Kind,
        retry: bool,
        relogin: bool = False,
        data_factory: Callable[[], dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> Any:
        """The single choke point for Letterboxd requests.

        Every request is paced through the shared pacer. A throttle signal (403, 429, a
        challenge page, a timeout or connection error) is reported, which starts a shared
        cooldown; with `retry` the request is sent once more after it (the wait is charged to
        the budget). A signal that survives raises BlockedError carrying
        `retry_after_seconds` (network errors are re-raised unchanged). Challenge pages are
        raised here, so no caller ever parses one. POSTs and `allow_redirects=False` GETs
        never follow redirects (a 307/308 would replay a body, credentials included).
        `data_factory` rebuilds the form body per attempt (a throttled response may rotate
        the CSRF cookie, so a retry must not resend the old token)."""
        follow = method == "GET" and bool(kwargs.pop("allow_redirects", True))
        kwargs.pop("allow_redirects", None)
        res: Any = None
        error: RequestException | None = None
        for _attempt in range(2 if retry else 1):
            res, error = None, None
            if data_factory is not None:
                kwargs["data"] = data_factory()
            try:
                res = self._roundtrip(method, url, kind, relogin, follow, kwargs)
            except RequestException as exc:
                error = exc
            retry_after = None
            if error is not None and not _counts_as_throttle(error):
                raise error  # DNS, TLS, proxy, offline: local trouble, not Cloudflare pushing back
            signal = error is not None or throttle_signal(res)
            if res is not None and signal:
                retry_after = parse_retry_after(_header(res, "Retry-After"), self.pacer.now())
            try:
                self._report(signal, retry_after)
            except BEST_EFFORT:
                if error is not None:
                    raise error from None  # the network failure is the news, not the pacer file
                # the block is the news; the cooldown could not be recorded
                details = {"status_code": res.status_code}
                if retry_after is not None:
                    details["retry_after_seconds"] = max(1, math.ceil(retry_after))
                raise BlockedError(
                    f"Letterboxd blocked or rate-limited the request (HTTP {res.status_code})",
                    details,
                ) from None
            if not signal:
                return res
        if error is not None:
            raise error
        details: dict[str, Any] = {}
        if res.status_code in (403, 429, 503):
            details["status_code"] = res.status_code
            message = f"Letterboxd blocked or rate-limited the request (HTTP {res.status_code})"
        else:
            message = "Letterboxd served a challenge page"
        with contextlib.suppress(*BEST_EFFORT):  # the block is the news, not a pacer file
            wait = self.pacer.retry_after(kind, self._account_key, relogin)
            details["retry_after_seconds"] = max(1, math.ceil(wait))
        raise BlockedError(message, details)

    def _warm_up(self) -> None:
        if not self._warmed:
            res = self._send("GET", BASE_URL, kind="read", retry=True)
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
        return self._send("GET", urljoin(BASE_URL, path_or_url), kind="read", retry=True, **kwargs)

    # auth

    def login(self, *, relogin: bool = False) -> None:
        """Log in with the configured credentials and cache the session cookies.

        `relogin` marks the expired-cached-session path: the pacer lets one such login per
        process through inside its login window."""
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
        try:
            res = self._send(
                "POST", LOGIN_URL, kind="login", retry=False, relogin=relogin, data=payload
            )
        except RequestException as exc:
            # the attempt is on record: the login window, not only a cooldown, bars the next one
            details: dict[str, Any] = {}
            with contextlib.suppress(*BEST_EFFORT):
                wait = self.pacer.retry_after("login", self._account_key)
                details["retry_after_seconds"] = max(1, math.ceil(wait))
            raise BlockedError(f"Network request failed ({type(exc).__name__})", details) from exc
        classify_status(res, what="login")
        reject_redirect(res, "login")
        body = _json_body(res, "login")
        if "result" not in body:
            raise UpstreamChangedError("Missing 'result' in login response")
        if body["result"] != "success":
            reason = _with_reason("Letterboxd login failed", body.get("messages")).rstrip(".")
            raise AuthError(f"{reason}. Check LBXD_USERNAME and LBXD_PASSWORD")
        self._authed = True
        path = self.session_path
        if path is not None:
            # under the session lock, so a rotation check never straddles this replacement
            with filelock.locked(path.with_name("session.lock")):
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
        self.login(relogin=True)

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
        token = self.csrf(csrf_path)  # the warm-up may rotate cookies: snapshot after it
        before = self._cookie_snapshot()
        res = send(token)
        if logged_out(res):
            # Safe to resubmit even a write: an explicit logged-out answer means the
            # server did not act on the request (nothing was saved).
            self.relogin()
            token = self.csrf(csrf_path)
            before = self._cookie_snapshot()
            res = send(token)
            if logged_out(res):
                raise AuthError("Letterboxd session is not logged in after re-login")
        if self._cookie_snapshot() != before:
            with contextlib.suppress(*BEST_EFFORT):  # best effort: rotated cookies keep the cache
                self._save_rotated_cookies()
        return res

    def _cookie_snapshot(self) -> list[tuple[str, str, str, str]]:
        return sorted(
            (r["domain"], r["path"], r["name"], r["value"]) for r in self._cookie_records()
        )

    def post_json(
        self,
        url: str,
        make_data: Callable[[str], dict[str, Any]],
        what: str,
        *,
        retry: bool = True,
    ) -> dict[str, Any]:
        """POST a JSON write endpoint (payload rebuilt per attempt) and classify the result."""
        target = urljoin(BASE_URL, url)
        path = urlparse(target).path
        res = self.authed_request(
            # POSTs never follow redirects: they would replay the body at the target
            lambda token: self._send(
                "POST",
                target,
                kind="write",
                retry=retry,
                data_factory=lambda: make_data(self._csrf_cookie(path) or token),
            ),
            logged_out=is_logged_out_json,
            csrf_path=path,
        )
        return check_json_result(res, what)

    def post_api(self, path: str, body: dict[str, Any], what: str) -> dict[str, Any]:
        """POST a JSON body to the site API (`/api/v0<path>`), as the page's own client
        does: the CSRF token goes in `X-CSRF-TOKEN`. Never retried: the API's writes
        (creating a log entry) are not idempotent."""
        target = urljoin(BASE_URL, API_PREFIX + path)
        res = self.authed_request(
            lambda token: self._send(
                "POST",
                target,
                kind="write",
                retry=False,
                json=body,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-CSRF-TOKEN": self._csrf_cookie("/") or token,
                },
            ),
            logged_out=is_logged_out_api,
        )
        return check_api_result(res, what)
