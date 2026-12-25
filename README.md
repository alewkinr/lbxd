# lbxd

Unofficial, agent-oriented, non-interactive Letterboxd CLI. Every command prints one JSON object
(stdout on success, stderr on failure) and uses meaningful exit codes. It never prompts.
The only plain-text outputs are for people: `--version`, the `--help` pages and shell completion.

Letterboxd has no public API, so `lbxd` logs in and scrapes the site. It manages the
watchlist and diary, downloads the account's data export, and supplies data (profile
digest, TMDB candidates with watched movies removed) for an agent that does the recommending.

## Install

```bash
uv tool install lbxd
lbxd --version
```

This needs Python 3.12 or newer. To run it without installing, use `uvx lbxd`. From a checkout, use
`uv tool install .`.

With Homebrew:

```bash
brew install alewkinr/tap/lbxd
```

### Shell completion

`lbxd --install-completion` sets up tab completion of commands and options for your current shell. It
edits your shell configuration, for example `~/.zshrc`. To add the script yourself, print it with
`lbxd --show-completion`. Completion works for `lbxd` on your `PATH`, not for `uv run lbxd`. Homebrew
installs it for you.

### Agent skill

`skills/SKILL.md` is a skill that teaches an agent to drive `lbxd` from any project. Install it with the
[skills.sh](https://skills.sh/alewkinr/lbxd/lbxd) installer, which needs Node.js and works for Claude Code
and other agents:

```bash
npx skills add alewkinr/lbxd --skill lbxd -g
```

`npx skills update lbxd` gets the newest version; upgrade `lbxd` at the same time. Without Node.js, download
the file for Claude Code:

```bash
mkdir -p ~/.claude/skills/lbxd
curl -fsSL https://raw.githubusercontent.com/alewkinr/lbxd/main/skills/SKILL.md \
  -o ~/.claude/skills/lbxd/SKILL.md
```

To work on the skill, link it from a checkout instead:

```bash
ln -s "$PWD/skills" ~/.claude/skills/lbxd
```

Update the skill when commands, output fields or exit codes change.

## Environment variables

| Variable | Needed by |
| --- | --- |
| `LBXD_USERNAME` | `watchlist`, `diary`, `export`, `profile`, `recommend-candidates` |
| `LBXD_PASSWORD` | same as above |
| `TMDB_API_KEY` | `recommend-candidates` (a TMDB v3 API key or a v4 read access token) |
| `LBXD_RATE` | optional: sustained Letterboxd requests per second, default `1`, allowed `0.1` to `5` |
| `LBXD_BURST` | optional: requests allowed in a burst, default `4`, allowed `1` to `20` |
| `LBXD_MAX_WAIT` | optional: seconds to wait out a throttle cooldown, default `60`, allowed `0` to `3600` |

Credentials are read from the environment only, never from arguments or output. A missing
variable exits with code 3 and a message naming it. `search` and `movie` need no credentials.

## Commands

Movies are identified by `slug` (for example `seven-samurai`) or a Letterboxd URL. Use
`lbxd search` first for free-text titles, then pass the chosen slug.

Every command prints one JSON object on one line. On success it is on stdout, stderr is empty, and
the object has `"status": "ok"` next to the fields in this table. On failure see
[Errors and exit codes](#errors-and-exit-codes).

| Command | Result fields |
| --- | --- |
| `lbxd search <query> [--page-size N] [--page-token T]` | `movies` (list of [Movie](#movie)), `next_page_token` |
| `lbxd movie <slug\|url> [--tmdb]` | `movie` ([Movie](#movie)) |
| `lbxd watchlist list [--page-size N] [--page-token T] [--refresh]` | `movies` (list of [Movie](#movie)), `next_page_token` |
| `lbxd watchlist add <slug\|url>` | `movie` ([Movie](#movie)) |
| `lbxd watchlist remove <slug\|url>` | `movie` ([Movie](#movie)) |
| `lbxd diary list [--since YYYY-MM-DD] [--page-size N] [--page-token T] [--refresh]` | `entries` (list of [Diary entry](#diary-entry)), `next_page_token` |
| `lbxd diary add <slug\|url> [--date YYYY-MM-DD] [--rating 0-5] [--liked] [--rewatch]` | the fields of a [Diary entry](#diary-entry) |
| `lbxd export [--force]` | `path`, `downloaded_at`, `cached`, `stale`, `files` ([Export](#export)) |
| `lbxd profile` | the fields of a [Profile](#profile) |
| `lbxd recommend-candidates [--page-size N] [--page-token T]` | `candidates` (list of [Candidate](#candidate)), `next_page_token` |

The global option `--max-wait SECONDS` goes before the command.

### Paging

`search` (10 items per page), `recommend-candidates` (20), `watchlist list` and `diary list` (100) page
the way Google's [AIP-158](https://google.aip.dev/158) describes. `--page-size` changes the page size.

- `next_page_token` is always present. While it is not empty, repeat the command with
  `--page-token` set to it to get the next page. Empty means the end.
- A page holds at most `--page-size` items. It can hold fewer, even none, before the end: only the
  empty token marks the end.
- A token is opaque: do not build, change or store it. Its format can change in any release.
- A token belongs to the command, query and `--since` that produced it. `--page-size` may change
  between pages.
- Items added or removed between two calls do not make other items repeat or disappear. If `lbxd`
  cannot find its place in the changed list, it refuses the token. The one exception is a movie logged
  more than once on the same day: adding or removing one of those entries can repeat or skip another.
- A refused token is exit 2, and the message says so: start again without the token.
- `search` ends at the first results page of Letterboxd, which can have more. Use a more exact query.

Each page is read again from the top of its list. `watchlist list` and `diary list` do so from the
15-minute list cache when it holds enough, and otherwise from Letterboxd; `search` sends one request
and `recommend-candidates` asks TMDB again for every seed. One call with a larger `--page-size`
therefore costs fewer requests than many small pages.

A large list read from Letterboxd takes a while, because `lbxd` sends about one request per second
after the first few. A watchlist page of the site holds 28 movies, so with the default pacing the
wait is about 15 seconds for `--page-size 500` and 30 seconds for 1000, plus login and network time. A
late page of a long list takes as long as one read of everything up to it. An old `--since` date does
not make a read slower: `--page-size` limits it. There is no wait when saved data answers.

### Saved data

A list can come from saved data: the 15-minute list cache or, for the watchlist, the downloaded
export (up to 24 hours old). The output does not say which. `--refresh` skips both and always
reads from Letterboxd. Watchlist movies served from the export carry only `slug`, `title`,
`year` and `url` (`directors` is empty and `letterboxd_id` is null); use `--refresh` when
`letterboxd_id` matters (the live watchlist read does not provide `directors` either).

### Diary add

`diary add` uses today when `--date` is missing, takes a `--rating` of 0 to 5 in steps of 0.5 (0
means unrated) and always leaves the review empty.

Diary add creates the entry through the site's JSON API (`POST /api/v0/production-log-entries`,
the call letterboxd.com's own diary form makes) and was verified against a real account on
2026-12-20. The unit tests still answer it with a synthetic response
(`tests/fixtures/save_diary_ok.json`). The watchlist and diary list scrapers are checked
against synthetic fixtures in unit tests and against the site in the live tests below.

### Profile and candidates

Candidates come from seeds: your highest-rated movies (4.0 or more,
up to 20, most recent first).

`profile` and `recommend-candidates` use the data export, which needs one Letterboxd
request per movie the first time it is seen (two for a movie known only by its
`boxd.it` short link: a redirect lookup, then the movie page; paced by the shared limiter,
by default about 1 per second, see Rate limiting and backoff). The first run on a large
history can take minutes, and longer when a throttle cooldown exceeds `--max-wait` (the run
then exits 6 with `retry_after_seconds`); later runs use the movie cache.

## Records

The examples here are indented for reading. The real output is on one line.

### Movie

```json
{
  "slug": "seven-samurai",
  "title": "Seven Samurai",
  "year": 1954,
  "directors": ["Akira Kurosawa"],
  "url": "https://letterboxd.com/film/seven-samurai/",
  "letterboxd_id": "51716",
  "tmdb_id": 346
}
```

- `year`, `url` and `letterboxd_id` can be `null`. `directors` can be empty: `watchlist list` never
  fills it. `letterboxd_id` can be `null` in `watchlist list` when the list came from the export.
- `slug` is `null` only for a candidate that Letterboxd does not know.
- `tmdb_id` is present only for `movie --tmdb`, and only when Letterboxd has the id.

### Diary entry

```json
{
  "movie": {
    "slug": "seven-samurai",
    "...": "..."
  },
  "watched_on": "2024-05-12",
  "rating": 4.5,
  "liked": true,
  "rewatch": false
}
```

`rating` is 0.5 to 5.0, or `null` when unrated. `diary add` returns the `--rating` it was given, so
`--rating 0` (unrated) comes back as `0`.

### Profile

```json
{
  "counts": {
    "watched": 812,
    "rated": 640,
    "diary_entries": 590,
    "rewatches": 41,
    "watchlist": 120
  },
  "rating_distribution": {
    "0.5": 3,
    "4": 120,
    "4.5": 80,
    "5": 31
  },
  "average_rating": 3.71,
  "top_rated": [
    {
      "slug": "seven-samurai",
      "title": "Seven Samurai",
      "year": 1954,
      "rating": 5.0
    }
  ],
  "recent_watches": [
    {
      "slug": "ran",
      "title": "Ran",
      "year": 1985,
      "watched_on": "2026-12-01",
      "rating": 4.5,
      "rewatch": false
    }
  ],
  "top_directors": [
    {
      "director": "Akira Kurosawa",
      "movies": 12
    }
  ]
}
```

`top_rated` and `recent_watches` hold at most 20 items, `top_directors` at most 10.
`average_rating` is `null` without ratings. In the two movie lists `slug`, `year` and the `rating`
of a watch can be `null`.

### Candidate

```json
{
  "movie": {
    "slug": "yojimbo",
    "title": "Yojimbo",
    "year": 1961,
    "...": "..."
  },
  "tmdb_id": 11878,
  "overview": "...",
  "genres": ["Action"],
  "vote_average": 8.0,
  "because_of": ["seven-samurai"],
  "letterboxd_match": true,
  "on_watchlist": false
}
```

`because_of` holds the slugs of your movies that led to the candidate. With
`"letterboxd_match": false` the movie has no slug and cannot be added to the watchlist.
`vote_average` can be `null`.

### Export

`path` is the directory with the extracted CSV files and `files` their names. `downloaded_at` is an
ISO 8601 time. `cached` is `true` when no download was needed. `stale` is `true` when the account
changed while the download was in flight.

## Rate limiting and backoff

Letterboxd sits behind Cloudflare, which answers bursts with 403/429, a "Just a moment..."
page or timeouts. `lbxd` acts like one polite browser and never works around a block.

- Pacing: every Letterboxd request goes through a token bucket (`LBXD_RATE` requests per second
  sustained, bursts of up to `LBXD_BURST`, a little random jitter, at least 2 s between writes).
  The state is kept in `pacing.json` in the cache directory and shared by all `lbxd` processes
  and accounts, so many short runs still add up to one polite client. TMDB requests are not paced.
- Backoff: a 429, a 403 that is a Cloudflare block (a challenge, `cf-mitigated` or
  `Retry-After`; a plain 403 such as a private profile is not), a 503 with `cf-mitigated` or
  `Retry-After`, a challenge page (even with HTTP 200), a timeout or a connection reset
  (DNS, TLS and refused connections are local and do not count) starts a cooldown that every process respects: 30 s, doubling per consecutive
  strike up to 600 s. A longer `Retry-After` header wins (capped at 3600 s). While strikes
  remain the rate is halved; one strike is forgiven per 5 quiet minutes.
- Waiting budget: `--max-wait SECONDS` (global option, before the command; default
  `LBXD_MAX_WAIT`, 60) limits only the time spent waiting out throttle cooldowns, including the
  wait before a retry. Ordinary pacing waits do not count, so a long `profile` run still
  completes. If a cooldown is longer than the budget left, `lbxd` exits 6 without sending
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
  `lbxd` call. A plain 403 (no Cloudflare block) and network failures without an active
  cooldown carry no hint (`details` is empty or holds only the status).
- List cache: `watchlist list` and `diary list` reuse a per-account cache for 15 minutes.
  `watchlist add|remove` and `diary add` update it, so your own writes show up at once.
  A fresh export that resolves without network can answer `watchlist list` with no request.
  Changes made on the website are not seen until the cache expires or you pass `--refresh`.

## Errors and exit codes

Failures print one JSON object to stderr and nothing to stdout.

```json
{
  "status": "error",
  "error": {
    "code": "blocked",
    "message": "...",
    "details": {}
  }
}
```

| Exit | `code` | Meaning |
| --- | --- | --- |
| 1 | `unexpected` | unexpected error |
| 1 | `unknown_outcome` | the connection or the Letterboxd server failed during `diary add`, or its answer was unreadable: the entry may be saved, so read `lbxd diary list --refresh` and retry only if it is missing |
| 2 | `usage` | wrong arguments or settings |
| 3 | `auth` | missing credentials or a failed login |
| 4 | `not_found` | no search results, or an unknown movie |
| 5 | `upstream_changed` | expected markup or fields are missing; `lbxd` needs a fix |
| 6 | `blocked` | blocked, rate-limited or a network failure |
| 7 | `rejected` | Letterboxd rejected the action; `message` ends with its reason |

`message` says what went wrong and, where you can fix it, what to do: it names the variable or option to
change. Read it, but let a program branch on `code`, because the wording can change in any release.

`details` is always an object and can be empty. On exit 6 it has `retry_after_seconds` when the wait is
known: whole seconds to wait before the next `lbxd` call. Any other key is a debugging aid.

`LBXD_DEBUG=1` adds the stack frames of an unexpected error (without messages) on stderr before
the error object.

## Stability

From 1.0 on, a breaking change to commands, options, output fields, error codes or exit codes needs a new
major version; before that, `CHANGELOG.md` lists each one. Removing or renaming any of them, or changing a
type or a meaning, is breaking. New ones, new `details` keys and a new `message` text are not, so ignore
what you do not know.

## Caches

Under `platformdirs.user_cache_dir("lbxd")`:

- `accounts/<username>-<hash>/session.json`: login cookies (mode 0600), reused until the session expires
- `accounts/<username>-<hash>/export/`: extracted export CSVs and `meta.json` (download time, `stale` flag)
- `accounts/<username>-<hash>/lists/`: the `watchlist` and `diary` list caches (15 minutes)
- `pacing.json`, `pacing.lock`: shared pacing and cooldown state (all accounts, per IP)
- `movies.sqlite`: public movie data (slug, ids, title, year, directors), shared by all accounts

The export is reused for 24 hours. A successful watchlist or diary write marks it stale, so
the next `profile` or `recommend-candidates` re-downloads it. Changes made on the Letterboxd
website are not noticed: run `lbxd export --force` after them.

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
LBXD_USERNAME=... LBXD_PASSWORD=... TMDB_API_KEY=... uv run pytest -m live

# also run the write check: adds a movie to the watchlist and removes it again
LBXD_LIVE_WRITE=1 LBXD_USERNAME=... LBXD_PASSWORD=... uv run pytest -m live
```

The credentialed check asserts the parsed watchlist and diary have the expected types and
fields (an empty account passes with empty lists), so a markup change fails there. The
watchlist/diary fixtures were written by hand and still need real, sanitized captures.

The live suite is paced too: one login per run and one shared pacing state, so a run sends
far fewer requests than the commands would. Run it rarely; if a run reports a block, wait
a few minutes (the live tests do not print `retry_after_seconds`; `lbxd` commands do) before
trying again.

Checks that need unset variables skip cleanly. The write check removes its movie in
fixture teardown, even when an assertion fails, and verifies the watchlist is back to
its starting state. Diary add is never run automatically because it creates a real entry.

## License

MIT. Portions derive from [letterboxd_stats](https://github.com/mBaratta96/letterboxd_stats)
(MIT, (c) 2024 mBaratta96); see `LICENCE`.
