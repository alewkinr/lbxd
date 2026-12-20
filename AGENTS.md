# Using lbx from an agent

`lbx` is a non-interactive Letterboxd CLI. Every command prints one JSON object with a
`status` field. Read stdout on success (exit 0); on failure stdout is empty and stderr holds
`{"status": "error", "error": {"code", "message", "details"}}`.

Setup: `LBX_USERNAME`, `LBX_PASSWORD` and (for `recommend-candidates`) `TMDB_API_KEY` must be
set in the environment. Full command reference: `README.md`.

## Rules

- Search before writing. `lbx search "<title>"`, pick the right movie yourself, then pass its
  `slug` to `watchlist add|remove` and `diary add`. Never guess a slug from a title.
- Identify movies by `slug` (or Letterboxd URL). Output always carries `slug`.
- Check `status`: `ok` (read), `added`, `removed`, `logged`, `error`. Confirm a write by its
  status, not by assuming success.
- Handle exit codes: 2 fix the arguments; 3 credentials missing or wrong, stop and tell the
  user; 4 not found, search again; 5 Letterboxd markup changed, report it, do not retry;
  6 blocked or rate-limited, wait `error.details.retry_after_seconds` (when present) before
  retrying; 7 Letterboxd rejected the action, read
  `error.details.messages`.
- A `recommend-candidates` entry with `letterboxd_match: false` (and `slug: null`) cannot be
  added to the watchlist. Mention it by title only.
- Candidates with `on_watchlist: true` are already saved; do not add them again.
- `diary add` creates a real diary entry every time. Do not repeat it for the same viewing.
  Omit the review; `lbx` never writes one. If it fails with `error.details.outcome` equal to
  `"unknown"` (a network failure while submitting), the entry may have been saved: run
  `lbx diary list --refresh` and check before trying again.
- After changes made on the Letterboxd website, run `lbx export --force` before `profile` or
  `recommend-candidates`. Writes made through `lbx` refresh the export automatically.
- The first `profile` or `recommend-candidates` run on a large history can take minutes
  (about one request per unseen movie, throttled). Allow a long timeout and do not interrupt
  it; later runs are fast. A cooldown longer than `--max-wait` ends the run with exit 6 and
  `retry_after_seconds`.
- Run `lbx` commands one at a time, never in parallel: all processes share one pacer, so
  parallel calls only queue up and trip Cloudflare sooner.
- On exit 6, wait at least `error.details.retry_after_seconds` before the next `lbx` call.
  Never loop on it. `--max-wait 0` makes `lbx` fail fast instead of waiting out a cooldown.
- Prefer cached reads. `watchlist list` and `diary list` report `source` (`live`, `cache`,
  `export`) and `as_of`; use `--refresh` only when fresh data matters (for example after a
  change made on the website).
- Never loop on login failures (exit 3, or exit 6 with a login-limit wait). Repeated logins
  get the IP flagged; stop and tell the user.
- You do the recommending. `lbx` only supplies ratings, history and unwatched candidates.
