"""Page tokens for the list commands, after Google's AIP-158 (`page_size`, `page_token`,
`next_page_token`).

A token names the query it belongs to, how many items came before it and the last of them.
The next call reads the list from the top again (or from a cache) and continues after that
item, so items added or removed in between neither repeat nor hide others. When the item itself
is gone the token is refused. Tokens are opaque to callers: their content may change any time.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from lbx.output import UsageError

OPTION = "--page-token"
_TOKEN_RE = re.compile(r"([1-9][0-9]{0,8})\.([0-9a-f]{6})\.([0-9a-f]{10})")


def _digest(parts: tuple[object, ...], length: int) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:length]


def _marks[T](items: Sequence[T], key: Callable[[T], object]) -> Iterator[str]:
    """One mark per item. Items with equal keys (a movie logged twice on one day) are told
    apart by their order."""
    seen: Counter[object] = Counter()
    for item in items:
        value = key(item)
        seen[value] += 1
        yield _digest((value, seen[value]), 10)


def _invalid(message: str) -> UsageError:
    return UsageError(f"{message}; start again without {OPTION}", {"variable": OPTION})


@dataclass(frozen=True)
class PageRequest:
    """A page of `size` items of the list that `query` names, after the item marked `after`."""

    size: int
    query: str
    offset: int = 0  # items before this page when the token was made
    after: str = ""  # mark of the last of them

    @classmethod
    def parse(cls, size: int, token: str, *query: str | None) -> PageRequest:
        """The page `token` points at (the first page when it is empty). `query` is the command
        and every argument that selects or orders its items."""
        name = _digest(query, 6)
        if not token:
            return cls(size, name)
        try:
            text = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
        except ValueError:
            text = ""
        match = _TOKEN_RE.fullmatch(text)
        if match is None:
            raise _invalid("Invalid page token")
        if match.group(2) != name:
            raise _invalid("The page token belongs to a different command or query")
        return cls(size, name, int(match.group(1)), match.group(3))

    @property
    def end(self) -> int:
        """Items from the top of an unchanged list to the end of this page. Read one more."""
        return self.offset + self.size

    def cut[T](
        self, items: Sequence[T], key: Callable[[T], object], *, complete: bool | None = None
    ) -> tuple[list[T], str]:
        """This page of `items` (the list from its top) and the next page's token, empty at
        the end. `complete` says whether `items` is the whole list; by default it is when it
        has no more than `end` items. A page can be short when items were added above it."""
        if complete is None:
            complete = len(items) <= self.end
        marks = list(_marks(items, key))
        start = 0
        if self.after:
            if self.after not in marks:
                raise _invalid("The list changed and the page token no longer fits it")
            start = marks.index(self.after) + 1
        page = list(items[start : start + self.size])
        stop = start + len(page)
        if stop == 0 or (complete and stop == len(items)):
            return page, ""
        text = f"{stop}.{self.query}.{marks[stop - 1]}"
        return page, base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
