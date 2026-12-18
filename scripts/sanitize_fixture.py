#!/usr/bin/env python3
"""Sanitize a saved Letterboxd page/response before committing it as a test fixture.

Usage: sanitize_fixture.py INPUT OUTPUT [--username NAME] [--scrub TEXT ...] [--keep-movies]

Removes scripts, styles and public reviews, and replaces CSRF tokens (inputs, meta
tags, JS and JSON), Cookie / Set-Cookie / Authorization headers, usernames, display
names (--scrub), account and diary-entry ids and avatar URLs with placeholders.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from lxml import html as lxml_html

PLACEHOLDER = "placeholder"


_INPUT_TAG = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_CSRF_NAME = re.compile(r"""\bname\s*=\s*["']?__csrf["']?""", re.IGNORECASE)
_VALUE_ATTR = re.compile(r"""(\bvalue\s*=\s*)(?:"[^"]*"|'[^']*'|[^\s>]*)""", re.IGNORECASE)
_AVATAR_URL = re.compile(
    r"https?://[a-z0-9.-]*ltrbxd\.com/(?:resized/)?avatar/[^\"'\s)]*", re.IGNORECASE
)
_JSON_NAME_FIELD = re.compile(
    r"""(?i)("(?:[A-Za-z_]*(?:member|reviewer|owner|user)[A-Za-z_]*(?:name|handle)|"""
    r"""displayName|review[A-Za-z_]*)"\s*:\s*)"(?:[^"\\]|\\.)*\""""
)
_JSON_ID_FIELD = re.compile(
    r"""(?i)("(?:[A-Za-z_]*(?:member|reviewer|owner|user)[A-Za-z_]*id)"\s*:\s*)(?:\d+|"[^"]*")"""
)


_META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_CSRF = re.compile(
    r"""\b(?:name|property|http-equiv)\s*=\s*["']?[^"'\s>]*csrf""", re.IGNORECASE
)
_CONTENT_ATTR = re.compile(r"""(\bcontent\s*=\s*)(?:"[^"]*"|'[^']*'|[^\s>]*)""", re.IGNORECASE)


def _scrub_csrf_meta(match: re.Match[str]) -> str:
    tag = match.group(0)
    if not _META_CSRF.search(tag):
        return tag
    return _CONTENT_ATTR.sub(rf'\g<1>"{PLACEHOLDER}"', tag)


def _scrub_csrf_input(match: re.Match[str]) -> str:
    tag = match.group(0)
    if not _CSRF_NAME.search(tag):
        return tag
    return _VALUE_ATTR.sub(rf'\g<1>"{PLACEHOLDER}"', tag)


def scrub_patterns(text: str, username: str | None = None, extra: Sequence[str] = ()) -> str:
    """Regex scrubbing shared by HTML and JSON: tokens, cookies, avatars, member ids."""
    # (Set-)Cookie and Authorization headers, whole line
    cleaned = re.sub(
        r"(?im)\b(?:set-cookie|cookie|authorization|proxy-authorization):[^\n<]*", "REDACTED", text
    )
    # csrf values in JS, attributes and JSON
    cleaned = re.sub(
        r"""(?i)(csrf[A-Za-z_.\-]*["']?\s*[:=]\s*["'])[^"']*(["'])""",
        rf"\g<1>{PLACEHOLDER}\g<2>",
        cleaned,
    )
    # form fields, whatever the attribute order
    cleaned = _INPUT_TAG.sub(_scrub_csrf_input, cleaned)
    cleaned = _META_TAG.sub(_scrub_csrf_meta, cleaned)
    cleaned = re.sub(r"(?i)(com\.xk72\.webparts\.csrf=)[^;\s\"']+", rf"\g<1>{PLACEHOLDER}", cleaned)
    cleaned = _AVATAR_URL.sub("avatar-placeholder", cleaned)
    cleaned = re.sub(
        r"""(?i)(data-(?:person|owner|member|username)=["'])[^"']*(["'])""",
        r"\g<1>user\g<2>",
        cleaned,
    )
    cleaned = re.sub(
        r"""(?i)(data-(?:person|owner|member)-id=["'])[^"']*(["'])""", r"\g<1>0\g<2>", cleaned
    )
    # diary entry (viewing) ids are account-specific
    cleaned = re.sub(r"(?i)\bviewing:\d+", "viewing:0", cleaned)
    cleaned = re.sub(r"""(?i)(data-viewing-id=["'])\d+(["'])""", r"\g<1>0\g<2>", cleaned)
    cleaned = re.sub(r"(?i)(diary-rating-)\d+", r"\g<1>0", cleaned)
    cleaned = _JSON_NAME_FIELD.sub(r'\g<1>"user"', cleaned)
    cleaned = _JSON_ID_FIELD.sub(r"\g<1>0", cleaned)
    for name in (*extra, username):
        if name:
            cleaned = re.sub(re.escape(name), "user", cleaned, flags=re.IGNORECASE)
    return cleaned


def sanitize(
    text: str,
    username: str | None = None,
    *,
    keep_movies: bool = False,
    extra: Sequence[str] = (),
) -> str:
    """Return `text` with secrets and personal data replaced by placeholders."""
    if text.lstrip().startswith(("{", "[")):
        cleaned = text
    else:
        cleaned = _sanitize_html(text, keep_movies=keep_movies)
    return scrub_patterns(cleaned, username, extra)


def _sanitize_html(text: str, *, keep_movies: bool = False) -> str:
    doc = lxml_html.fromstring(text)
    for el in doc.xpath("//script | //style | //noscript | //svg"):
        el.getparent().remove(el)
    # Public search results are movie data (poster markup carries the slug); keep them on request.
    drop = "contains(@class, 'review')"
    if not keep_movies:
        drop = "contains(@class, 'production-viewing') or " + drop
    for el in doc.xpath(f"//*[{drop}]"):
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)
    return lxml_html.tostring(doc, encoding="unicode", doctype="<!DOCTYPE html>")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--username", default=None, help="account username to scrub")
    parser.add_argument(
        "--scrub",
        action="append",
        default=[],
        metavar="TEXT",
        help="extra text to replace (e.g. the account's display name); repeatable",
    )
    parser.add_argument(
        "--keep-movies", action="store_true", help="keep movie poster blocks (public search pages)"
    )
    args = parser.parse_args(argv)
    args.output.write_text(
        sanitize(
            args.input.read_text(), args.username, keep_movies=args.keep_movies, extra=args.scrub
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
