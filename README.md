# lbx

Agent-oriented, non-interactive Letterboxd CLI. Every command prints one JSON object
(stdout on success, stderr on failure) and uses meaningful exit codes. It never prompts.
The only plain-text outputs are `--version` and the human-readable `--help` pages.

Letterboxd has no public API, so `lbx` logs in and scrapes the site. It manages the
watchlist and diary, downloads the account's data export, and supplies data (profile
digest, TMDB candidates with watched movies removed) for an agent that does the recommending.

## Install

```bash
uv tool install .
lbx --version
```

Python 3.12 or newer.

### Agent skill

`skills/lbx/` is a skill that teaches an agent to drive `lbx` from any project. For Claude Code,
link it into your skills directory from this checkout:

```bash
ln -s "$PWD/skills/lbx" ~/.claude/skills/lbx
```

Update the skill when commands, output fields or exit codes change.

## Environment variables

| Variable | Needed by |
| --- | --- |
| `LBX_USERNAME` | `watchlist`, `diary`, `export`, `profile`, `recommend-candidates` |
| `LBX_PASSWORD` | same as above |
| `TMDB_API_KEY` | `recommend-candidates` (a TMDB v3 API key or a v4 read access token) |
| `LBX_RATE` | optional: sustained Letterboxd requests per second, default `1`, allowed `0.1` to `5` |
| `LBX_BURST` | optional: requests allowed in a burst, default `4`, allowed `1` to `20` |
| `LBX_MAX_WAIT` | optional: seconds to wait out a throttle cooldown, default `60`, allowed `0` to `3600` |

Credentials are read from the environment only, never from arguments or output. A missing
variable exits with code 3 and a message naming it. `search` and `movie` need no credentials.

## Commands

Movies are identified by `slug` (for example `seven-samurai`) or a Letterboxd URL. Use
`lbx search` first for free-text titles, then pass the chosen slug.

| Command | Result |
| --- | --- |
| `lbx search <query> [--limit N]` | `{"status": "ok", "movies": [Movie...]}` |
| `lbx movie <slug\|url> [--tmdb]` | `{"status": "ok", "movie": Movie}` |
| `lbx watchlist list [--limit N] [--page N] [--refresh]` | `{"status": "ok", "movies": [Movie...], "truncated": bool}` |
| `lbx watchlist add <slug\|url>` | `{"status": "ok", "movie": Movie}` |
| `lbx watchlist remove <slug\|url>` | `{"status": "ok", "movie": Movie}` |
| `lbx diary list [--since YYYY-MM-DD] [--limit N] [--page N] [--refresh]` | `{"status": "ok", "entries": [...], "truncated": bool}` |
| `lbx diary add <slug\|url> [--date YYYY-MM-DD] [--rating 0-5] [--liked] [--rewatch]` | `{"status": "ok", "movie": Movie, "watched_on", "rating", "liked", "rewatch"}` |
| `lbx export [--force]` | `{"status": "ok", "path", "downloaded_at", "cached", "stale", "files"}` |
| `lbx profile` | `{"status": "ok", "counts", "rating_distribution", "average_rating", "top_rated", "recent_watches", "top_directors"}` |
| `lbx recommend-candidates [--limit N]` | `{"status": "ok", "candidates": [...]}` |

Movie record:

```json
{"slug": "seven-samurai", "title": "Seven Samurai", "year": 1954,
 "directors": ["Akira Kurosawa"], "url": "https://letterboxd.com/film/seven-samurai/",
 "letterboxd_id": "51716", "tmdb_id": 346}
```

`tmdb_id` appears only for `lbx movie --tmdb`.

`watchlist list` and `diary list` return one page of at most `--limit` items (default 100).
`"truncated": true` means more items follow; ask for them with `--page 2` and the same
`--limit`. A page past the end is empty. Page numbers count from the top of the list as it is
now: if an item is added or removed between two calls, later pages shift by one, so start again
at page 1. Pages the 15-minute list cache does not cover are read from Letterboxd from the top
of the list, so one call with a larger `--limit` costs fewer requests than many small pages.

A list can come from saved data: the 15-minute list cache or, for the watchlist, the downloaded
export (up to 24 hours old). The output does not say which. `--refresh` skips both and always
reads from Letterboxd. Watchlist movies served from the export carry only `slug`, `title`,
`year` and `url` (`directors` is empty and `letterboxd_id` is null); use `--refresh` when
`letterboxd_id` matters (the live watchlist read does not provide `directors` either).

Diary list entry (`rating` is 0.5 to 5.0 or `null`):

```json
{"movie": {"slug": "seven-samurai", "...": "..."}, "watched_on": "2024-05-12",
 "rating": 4.5, "liked": true, "rewatch": false}
```

Diary add (`--date` defaults to today, `--rating` is 0 to 5 in steps of 0.5; the review is
always empty):

```json
{"status": "ok", "movie": {"slug": "seven-samurai", "...": "..."},
 "watched_on": "2026-12-17", "rating": 4.5, "liked": true, "rewatch": false}
```

Diary add creates the entry through the site's JSON API (`POST /api/v0/production-log-entries`,
the call letterboxd.com's own diary form makes) and was verified against a real account on
2026-12-20. The unit tests still answer it with a synthetic response
(`tests/fixtures/save_diary_ok.json`). The watchlist and diary list scrapers are checked
against synthetic fixtures in unit tests and against the site in the live tests below.

Profile (`lbx profile`; ratings are 0.5 to 5.0, `top_rated` and `recent_watches` hold at
most 20 items, `top_directors` at most 10, and `average_rating` is `null` without ratings):

```json
{"status": "ok",
 "counts": {"watched": 812, "rated": 640, "diary_entries": 590, "rewatches": 41,
            "watchlist": 120},
 "rating_distribution": {"0.5": 3, "4": 120, "4.5": 80, "5": 31},
 "average_rating": 3.71,
 "top_rated": [{"slug": "seven-samurai", "title": "Seven Samurai", "year": 1954,
                "rating": 5.0}],
 "recent_watches": [{"slug": "ran", "title": "Ran", "year": 1985,
                     "watched_on": "2026-12-01", "rating": 4.5, "rewatch": false}],
 "top_directors": [{"director": "Akira Kurosawa", "movies": 12}]}
```

Candidate (from `recommend-candidates`):

```json
{"movie": {"slug": "yojimbo", "title": "Yojimbo", "year": 1961, "...": "..."},
 "tmdb_id": 11878, "overview": "...", "genres": ["Action"], "vote_average": 8.0,
 "because_of": ["seven-samurai"], "letterboxd_match": true, "on_watchlist": false}
```

Candidates Letterboxd does not know have `"slug": null` and `"letterboxd_match": false`;
they cannot be added to the watchlist. Seeds are your highest-rated movies (4.0 or more,
up to 20, most recent first), chosen internally.

`profile` and `recommend-candidates` use the data export, which needs one Letterboxd
request per movie the first time it is seen (two for a movie known only by its
`boxd.it` short link: a redirect lookup, then the movie page; paced by the shared limiter,
by default about 1 per second, see Rate limiting and backoff). The first run on a large
history can take minutes, and longer when a throttle cooldown exceeds `--max-wait` (the run
then exits 6 with `retry_after_seconds`); later runs use the movie cache.

## Rate limiting and backoff

Letterboxd sits behind Cloudflare, which answers bursts with 403/429, a "Just a moment..."
page or timeouts. `lbx` acts like one polite browser and never works around a block.

- Pacing: every Letterboxd request goes through a token bucket (`LBX_RATE` requests per second
  sustained, bursts of up to `LBX_BURST`, a little random jitter, at least 2 s between writes).
  The state is kept in `pacing.json` in the cache directory and shared by all `lbx` processes
  and accounts, so many short runs still add up to one polite client. TMDB requests are not paced.
- Backoff: a 429, a 403 that is a Cloudflare block (a challenge, `cf-mitigated` or
  `Retry-After`; a plain 403 such as a private profile is not), a 503 with `cf-mitigated` or
  `Retry-After`, a challenge page (even with HTTP 200), a timeout or a connection reset
  (DNS, TLS and refused connections are local and do not count) starts a cooldown that every process respects: 30 s, doubling per consecutive
  strike up to 600 s. A longer `Retry-After` header wins (capped at 3600 s). While strikes
  remain the rate is halved; one strike is forgiven per 5 quiet minutes.
- Waiting budget: `--max-wait SECONDS` (global option, before the command; default
  `LBX_MAX_WAIT`, 60) limits only the time spent waiting out throttle cooldowns, including the
  wait before a retry. Ordinary pacing waits do not count, so a long `profile` run still
  completes. If a cooldown is longer than the budget left, `lbx` exits 6 without sending
  anything. `--max-wait 0` never waits out a cooldown.
- Retries: page reads and watchlist add/remove are retried once after the cooldown, if it fits
  the budget. Login and `diary add` are never retried after a throttle signal or network
  failure.
- Logins: at most one login per account per 5 minutes. A second one inside that window exits 6
  instead of sending, because repeated logins get the IP flagged. The one exception is a
  single re-login per process after the cached session expired, allowed once 30 s have passed
  since the last login.
- Exit 6 errors caused by a throttle signal or a refused wait carry
  `error.details.retry_after_seconds` (whole seconds): wait at least that long before the next
  `lbx` call. A plain 403 (no Cloudflare block) and network failures without an active
  cooldown carry no hint (`details` is empty or holds only the status).
- List cache: `watchlist list` and `diary list` reuse a per-account cache for 15 minutes.
  `watchlist add|remove` and `diary add` update it, so your own writes show up at once.
  A fresh export that resolves without network can answer `watchlist list` with no request.
  Changes made on the website are not seen until the cache expires or you pass `--refresh`.

## Status values

`ok` (the command succeeded, a read or a write) or `error`. The exit code says the same.

## Errors and exit codes

Failures print `{"status": "error", "error": {"code", "message", "details"}}` to stderr and
nothing to stdout. Argument-parsing failures use the same format.

| Exit | Meaning |
| --- | --- |
| 0 | success |
| 1 | unexpected error (set `LBX_DEBUG=1` for the stack frames, without messages, on stderr); also `diary add` when a network failure left its outcome unknown (`details.outcome` is `"unknown"`: check `lbx diary list --refresh` before retrying) |
| 2 | usage error |
| 3 | auth: missing credentials or login failed |
| 4 | not found: no search results, unknown slug |
| 5 | upstream changed: expected markup or fields missing; a scraper fix is needed |
| 6 | blocked, rate-limited (HTTP 403/429) or a network failure |
| 7 | Letterboxd rejected the action; `details.messages` has its messages |

## Caches

Under `platformdirs.user_cache_dir("lbx")`:

- `accounts/<username>-<hash>/session.json`: login cookies (mode 0600), reused until the session expires
- `accounts/<username>-<hash>/export/`: extracted export CSVs and `meta.json` (download time, `stale` flag)
- `accounts/<username>-<hash>/lists/`: the `watchlist` and `diary` list caches (15 minutes)
- `pacing.json`, `pacing.lock`: shared pacing and cooldown state (all accounts, per IP)
- `movies.sqlite`: public movie data (slug, ids, title, year, directors), shared by all accounts

The export is reused for 24 hours. A successful watchlist or diary write marks it stale, so
the next `profile` or `recommend-candidates` re-downloads it. Changes made on the Letterboxd
website are not noticed: run `lbx export --force` after them.

## Development

```bash
uv sync
uv run pytest
uv run ruff check
uv run ruff format --check
```

Unit tests use no network. Scraper parsing is tested against fixtures in `tests/fixtures/`.
Fixtures saved from logged-in pages must go through the sanitizer first:

```bash
uv run python scripts/sanitize_fixture.py INPUT OUTPUT --username NAME
```

It replaces CSRF tokens, cookies, usernames, account ids, avatar URLs and review text.
`tests/test_fixture_hygiene.py` fails if a fixture still contains such values. Fixtures that
are not real captures start with `"_synthetic": true`.

## Live smoke tests

`uv run pytest` never touches the network. The live suite hits real Letterboxd and
TMDB to catch markup changes; it is skipped by default and selected with `-m live`:

```bash
# public checks only (search, movie page, boxd.it redirect, /tmdb/346)
uv run pytest -m live

# add credentialed checks (login, watchlist/diary page 1) and TMDB checks
LBX_USERNAME=... LBX_PASSWORD=... TMDB_API_KEY=... uv run pytest -m live

# also run the write check: adds a movie to the watchlist and removes it again
LBX_LIVE_WRITE=1 LBX_USERNAME=... LBX_PASSWORD=... uv run pytest -m live
```

The credentialed check asserts the parsed watchlist and diary have the expected types and
fields (an empty account passes with empty lists), so a markup change fails there. The
watchlist/diary fixtures were written by hand and still need real, sanitized captures.

The live suite is paced too: one login per run and one shared pacing state, so a run sends
far fewer requests than the commands would. Run it rarely; if a run reports a block, wait
a few minutes (the live tests do not print `retry_after_seconds`; `lbx` commands do) before
trying again.

Checks that need unset variables skip cleanly. The write check removes its movie in
fixture teardown, even when an assertion fails, and verifies the watchlist is back to
its starting state. Diary add is never run automatically because it creates a real entry.

## License

MIT. Portions derive from [letterboxd_stats](https://github.com/mBaratta96/letterboxd_stats)
(MIT, (c) 2024 mBaratta96); see `LICENCE`.
