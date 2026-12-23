---
worth: yes
added: 2026-12-20
---
# soak-test the pacing defaults with real agent use

The anti-throttling defaults (`LBXD_RATE=1.0`, `LBXD_BURST=4`, 2 s write spacing, a 30 s cooldown
doubling to 10 min) are informed guesses from a few Cloudflare blocks seen during development. Only
days of real agent use show whether they keep the account clear of blocks without making the agent
needlessly slow.

Use `lbxd` from the personal agent for a few days. Note every exit 6, its `retry_after_seconds`, and what
the agent was doing at the time. Tune the defaults if blocks still happen, or loosen them if none do and
the waits hurt. Blocks 1.0.
