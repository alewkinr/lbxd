import importlib.util
import json
import re
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
SCRIPT = Path(__file__).parent.parent / "scripts" / "sanitize_fixture.py"
CSRF_VALUE = re.compile(r"""csrf[A-Za-z_.\-]*["']?\s*[:=]\s*["']([^"']*)["']""", re.IGNORECASE)
INPUT_TAG = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
INPUT_VALUE = re.compile(r"""\bvalue\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]*))""", re.IGNORECASE)
AVATAR_URL = re.compile(r"ltrbxd\.com/(?:resized/)?avatar/", re.IGNORECASE)
MEMBER_ATTR = re.compile(
    r"""data-(?:person|owner|member|username)(?:-id)?=["']([^"']*)["']""", re.IGNORECASE
)
JSON_MEMBER = re.compile(
    r""""(?:[A-Za-z_]*(?:member|reviewer|owner|user)[A-Za-z_]*(?:name|handle|id)|displayName"""
    r"""|review[A-Za-z_]*)"\s*:\s*("(?:[^"\\]|\\.)*"|\d+)""",
    re.IGNORECASE,
)
META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
META_CSRF = re.compile(
    r"""\b(?:name|property|http-equiv)\s*=\s*["']?[^"'\s>]*csrf""", re.IGNORECASE
)
META_CONTENT = re.compile(r"""\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]*))""", re.IGNORECASE)
COOKIE_HEADER = re.compile(r"(?im)\b(?:set-cookie|cookie|authorization):\s*\S")
ALLOWED = {"", "placeholder"}
MEMBER_ALLOWED = ALLOWED | {"user", "0", '"user"'}
CONFIGURED_USERNAMES = {"alice"}


def fixture_files():
    return sorted(p for p in FIXTURES.iterdir() if p.is_file() and p.suffix != ".zip")


def _load_sanitizer():
    spec = importlib.util.spec_from_file_location("sanitize_fixture", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def assert_no_csrf_meta(text: str, name: str) -> None:
    """A csrf <meta> tag (any attribute order) must carry a placeholder."""
    for tag in META_TAG.findall(text):
        if META_CSRF.search(tag):
            for match in META_CONTENT.finditer(tag):
                value = next(g for g in match.groups() if g is not None)
                assert value in ALLOWED, f"csrf meta content in {name}"


def assert_no_csrf_inputs(text: str, name: str) -> None:
    """Every csrf form field must carry a placeholder, whatever the attribute order."""
    for tag in INPUT_TAG.findall(text):
        if re.search(r"""name\s*=\s*["']?__csrf""", tag, re.IGNORECASE):
            for match in INPUT_VALUE.finditer(tag):
                value = next(g for g in match.groups() if g is not None)
                assert value in ALLOWED, f"csrf input value in {name}"


@pytest.mark.parametrize("path", fixture_files(), ids=lambda p: p.name)
def test_fixture_has_no_secrets(path):
    text = path.read_text()
    for match in CSRF_VALUE.finditer(text):
        assert match.group(1) in ALLOWED, f"csrf value in {path.name}"
    assert_no_csrf_inputs(text, path.name)
    assert_no_csrf_meta(text, path.name)
    assert not COOKIE_HEADER.search(text), f"cookie or authorization header in {path.name}"
    assert not AVATAR_URL.search(text), f"avatar URL in {path.name}"
    for match in MEMBER_ATTR.finditer(text):
        assert match.group(1) in MEMBER_ALLOWED, f"member attribute in {path.name}"
    for match in JSON_MEMBER.finditer(text):
        assert match.group(1) in MEMBER_ALLOWED, f"member field in {path.name}"
    assert "set-cookie" not in text.lower()
    assert "com.xk72.webparts.csrf=" not in text
    import os

    for name in CONFIGURED_USERNAMES | {os.environ.get("LBXD_USERNAME", "").lower()} - {""}:
        assert name not in text.lower(), f"username {name!r} in {path.name}"


@pytest.mark.parametrize(
    "path", [p for p in fixture_files() if p.suffix == ".json"], ids=lambda p: p.name
)
def test_json_fixtures_are_synthetic_or_real(path):
    data = json.loads(path.read_text())
    assert isinstance(data, dict | list)


def test_sanitizer_scrubs_tokens_and_usernames():
    sanitize = _load_sanitizer().sanitize
    raw = (
        "<html><head><script>supermodelCSRF = 'abc123def';</script></head><body>"
        '<input type="hidden" name="__csrf" value="abc123def" />'
        '<article class="production-viewing" data-person="bob"><p>my review</p></article>'
        "<p>Set-Cookie: a=b</p></body></html>"
    )
    out = sanitize(raw, "bob")
    assert "abc123def" not in out
    assert "bob" not in out
    assert "my review" not in out
    assert "a=b" not in out
    assert 'value="placeholder"' in out


def test_sanitizer_json_passthrough_scrubs_csrf():
    sanitize = _load_sanitizer().sanitize
    out = sanitize('{"__csrf": "secret", "result": true}')
    assert "secret" not in out
    assert json.loads(out)["result"] is True


@pytest.mark.parametrize(
    "tag",
    [
        '<input type="hidden" value="tok123" name="__csrf">',
        '<input name="__csrf" type="hidden" value="tok123" />',
        "<input name='__csrf' class=\"x\" value='tok123'>",
    ],
)
def test_sanitizer_scrubs_csrf_inputs_in_any_attribute_order(tag):
    sanitize = _load_sanitizer().sanitize
    out = sanitize(f"<html><body><form>{tag}</form></body></html>")
    assert "tok123" not in out
    assert_no_csrf_inputs(out, "case")
    with pytest.raises(AssertionError):
        assert_no_csrf_inputs(tag, "raw")


def test_sanitizer_scrubs_avatars_and_member_fields():
    sanitize = _load_sanitizer().sanitize
    raw = (
        '<html><body><div data-member-id="12345" data-member="bobby">'
        '<img src="https://a.ltrbxd.com/resized/avatar/upload/1/2/3/avtr-0-48.jpg?v=9">'
        '<img src="https://s.ltrbxd.com/avatar/upload/1/2/3/a.jpg"></div></body></html>'
    )
    out = sanitize(raw)
    for leaked in ("12345", "bobby", "/avatar/"):
        assert leaked not in out
    assert not AVATAR_URL.search(out)
    out = sanitize('{"memberId": 99, "reviewText": "great", "displayName": "Bob", "result": true}')
    assert json.loads(out) == {
        "memberId": 0,
        "reviewText": "user",
        "displayName": "user",
        "result": True,
    }
    assert JSON_MEMBER.search('{"memberId": 99}').group(1) not in MEMBER_ALLOWED


def test_sanitizer_scrubs_cookie_headers_and_csrf_meta_tags():
    sanitize = _load_sanitizer().sanitize
    raw = (
        '<html><head><meta name="csrf-token" content="meta-tok-1">'
        '<meta content="meta-tok-2" property="x-csrf">'
        "<meta name='description' content='keep me'></head><body>"
        "<pre>Cookie: sessionid=abc123; com.xk72.webparts.csrf=cookie-tok\n"
        "Authorization: Bearer bearer-tok\n"
        "</pre></body></html>"
    )
    out = sanitize(raw)
    for leaked in ("meta-tok-1", "meta-tok-2", "abc123", "cookie-tok", "bearer-tok"):
        assert leaked not in out
    assert "keep me" in out
    assert_no_csrf_meta(out, "case")
    assert not COOKIE_HEADER.search(out.replace("REDACTED", ""))
    with pytest.raises(AssertionError):
        assert_no_csrf_meta(raw, "raw")
    assert COOKIE_HEADER.search(raw)


def test_sanitizer_scrubs_diary_entry_ids_and_display_names():
    sanitize = _load_sanitizer().sanitize
    raw = (
        '<html><body><tr data-viewing-id="1634248430" data-object-id="viewing:1634248430">'
        "<p>Jane Doe's diary</p></tr></body></html>"
    )
    out = sanitize(raw, "jane", extra=["Jane Doe"])
    assert "1634248430" not in out and "Jane" not in out and "Doe" not in out
