---
worth: later
where: src/lbxd/profile.py:190
added: 2026-12-25
---
# reuse TMDB answers between candidate pages

Each `recommend-candidates` page asks TMDB again for the recommendations and similar movies of every seed:
up to 40 requests (20 seeds) before the first candidate of the page. Split from the item on cheaper later
list pages, which covered the watchlist and the diary.

The ranking needs every seed, so a later page cannot skip them. Saving the TMDB answers for a short time
would. Worth it only if agents page through candidates often: TMDB calls are not paced and do not count
against Letterboxd.
