"""Page tokens for the list commands, after Google's AIP-158 (`page_size`, `page_token`,
`next_page_token`).

A token names the query it belongs to, how many items came before it and the last of them.
The next call finds that item again and continues after it, so items added or removed in between
neither repeat nor hide others. The count is only a hint where to look: the call can read the list
from its top, or a part of it around that place. When the item itself is gone the token is refused.
Tokens are opaque to callers: their content may change any time.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from lbxd.output import UsageError

OPTION = "--page-token"
_TOKEN_RE = re.compile(r"([1-9][0-9]{0,8})\.([0-9a-f]{6})\.([0-9a-f]{10})")


def _digest(parts: tuple[object, ...], length: int) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:length]


def _marks[T](items: Sequence[T], key: Callable[[T], object]) -> Iterator[str]:
    """One mark per item. Items with equal keys are told apart by their order."""
    seen: Counter[object] = Counter()
    for item in items:
        value = key(item)
        seen[value] += 1
        yield _digest((value, seen[value]), 10)


def _invalid(message: str) -> UsageError:
    return UsageError(f"{message}; start again without {OPTION}")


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

    def find[T](self, items: Sequence[T], key: Callable[[T], object]) -> int | None:
        """Index in `items` where this page starts, None when the item before it is not there."""
        if not self.after:
            return 0
        for index, mark in enumerate(_marks(items, key), start=1):
            if mark == self.after:
                return index
        return None

    def cut[T](
        self,
        items: Sequence[T],
        key: Callable[[T], object],
        *,
        complete: bool | None = None,
        above: int = 0,
    ) -> tuple[list[T], str]:
        """This page of `items` and the next page's token, empty at the end. `items` is the list
        from its top, or a part of it with `above` items before it. `complete` says whether it
        reaches the end of the list; by default it does when it has no more than `end` items.
        A page can be short when items were added above it."""
        if complete is None:
            complete = len(items) <= self.end
        start = self.find(items, key)
        if start is None:
            raise _invalid("The list changed and the page token no longer fits it")
        page = list(items[start : start + self.size])
        stop = start + len(page)
        if stop == 0 or (complete and stop == len(items)):
            return page, ""
        mark = list(_marks(items[:stop], key))[-1]
        text = f"{above + stop}.{self.query}.{mark}"
        return page, base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
