---
worth: later
where: src/lbxd/letterboxd/client.py:153
added: 2026-12-23
---
# read later list pages without starting from the top

`--page-token` reads the list from its first item when the 15-minute cache does not hold enough, so walking
a long list in small pages repeats requests: a 500-movie watchlist read 100 at a time costs about 56 site
pages instead of 18 (at 28 movies per site page). One call with a large `--page-size` avoids it, and the
README and the skill say so.

If agents page through long lists anyway, start at the site page where the token's last item was and look
for that item there. The token is opaque (`src/lbxd/paging.py`), so its content can change without breaking
callers. `recommend-candidates` has the same shape: each page asks TMDB again for every seed.
