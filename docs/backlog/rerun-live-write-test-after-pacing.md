---
worth: yes
where: tests/live/test_live_write.py
added: 2026-12-20
---
# re-run the live watchlist write test on the paced client

The watchlist add/remove live test last ran before the anti-throttling merge (PR #1). Since then, every
request goes through the pacer, watchlist writes retry once, the test's start scan must cover every
page or it skips, and teardown removes only the slug the test added. None of that has run live.

Run `LBX_LIVE_WRITE=1 uv run pytest -m live tests/live/test_live_write.py` once and check that the
watchlist is unchanged afterwards (same count and order). Blocks 1.0.
