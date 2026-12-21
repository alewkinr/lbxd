---
worth: yes
added: 2026-12-20
---
# ship an agent skill for lbx

`AGENTS.md` only reaches agents working inside this repo. An agent that calls `lbx` from elsewhere,
such as a personal assistant managing the watchlist and diary, gets no guidance on how to drive it.

A skill folder (`SKILL.md` plus references if needed) would carry that guidance to any session:

- the commands and their options, with one example each;
- the JSON output contract (`status`, `source`/`as_of`) and the exit codes;
- exit 6: wait `retry_after_seconds`, never retry immediately, run commands one at a time;
- when to pass `--refresh` and `--max-wait`;
- the env vars: `LBX_USERNAME`, `LBX_PASSWORD`, `TMDB_API_KEY`, and the pacing settings
  `LBX_RATE`, `LBX_BURST`, `LBX_MAX_WAIT`;
- writes (watchlist add/remove, diary add) only on the user's request; a diary add with
  `outcome: unknown` is checked with `lbx diary list --refresh`, not resubmitted.

Raised after the anti-throttling merge (PR #1), when no skill turned up to review.
