---
worth: later
where: src/lbx/letterboxd/client.py:153
added: 2026-12-23
---
# read later list pages without starting from the top

`--page N` reads the list from its first item when the 15-minute cache does not hold enough, so walking a
long list in small pages repeats requests: a 500-movie watchlist read 100 at a time costs about 56 site
pages instead of 18 (at 28 movies per site page). One call with a large `--limit` avoids it, and the README
and the skill say so.

If agents page through long lists anyway, continue from the cached prefix, and check that the last
cached item is still where it was so that a changed list is noticed.
