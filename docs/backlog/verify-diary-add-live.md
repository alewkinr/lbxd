---
worth: yes
where: src/lbx/letterboxd/client.py:357
added: 2026-12-20
---
# verify diary add against a real account

`diary add` is the only write never run against Letterboxd. Its success fixture
`tests/fixtures/save_diary_ok.json` is synthetic, and the README marks the command unverified. The
request shape, the response parsing and the `outcome: unknown` path are all untested for real.

Run it once on a real account with a throwaway movie and date, check the entry on the site, then delete
it by hand. If it works, replace the synthetic fixture with a sanitized capture
(`scripts/sanitize_fixture.py`) and drop the "unverified" note from the README and CLAUDE.md. Blocks 1.0.
