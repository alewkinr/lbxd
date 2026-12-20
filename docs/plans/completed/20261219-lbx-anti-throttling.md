# lbx anti-throttling: shared pacing, backoff and fewer requests

## Overview
- Letterboxd sits behind Cloudflare. Bursts of requests get answered with 403/429, a
  "Just a moment..." challenge page, or 30-second timeouts with no bytes; repeated logins
  get the IP flagged (even the home page is then challenged) and the login form escalates to
  Turnstile. A 20-45 s pause has cleared every block seen so far.
- Today each `lbx` process paces nothing except movie lookups (`moviecache._throttle`, per
  process), an agent runs `lbx` as many short processes, and the live tests re-read the whole
  watchlist many times. The result: agents and test runs trip Cloudflare.
- Goal: `lbx` behaves like one polite browser. It sends fewer requests (list cache with
  write-through, zero-cost export-backed watchlist reads, one login per window), spaces the
  rest through a pacer shared by every `lbx` process, pauses everything as soon as Cloudflare
  pushes back, retries only what is safe, and tells the agent exactly how long to wait.
- Non-goals: rotating IPs or proxies, solving or bypassing Cloudflare challenges, or any
  other evasion. A block is respected and reported, never worked around.

## Context (from discovery)
- Repo: `/Users/ramil/tech/github.com/alewkinr/lbx`, Python >= 3.12, uv, Typer, curl_cffi.
- Every Letterboxd request goes through `LetterboxdClient`'s curl_cffi session
  (`src/lbx/letterboxd/session.py`: warm-up GET, `get`, `login` POST, `post_json`), except
  three direct `self.session.get` calls in `src/lbx/letterboxd/client.py` (short link
  ~line 81, search with `impersonate=SEARCH_IMPERSONATE` ~line 99, `/tmdb/<id>/` ~line 291).
  The export download (`download_export`) already uses `self.get`. Plain GETs follow
  redirects automatically today.
- `output.LbxError(message, details)` is the error constructor; `classify_status` maps
  403/429 to `BlockedError` (exit 6); `challenge_page`/`reject_challenge` detect
  interstitials but only some call sites check; `cli.py` maps `RequestException` to exit 6.
- `authed_request` (`session.py` ~467-473) re-logs in once and resubmits when a response shows
  an explicit logout; for diary saves this is required behaviour (`test_diary.py` ~328-341)
  because a logged-out response means nothing was saved.
- `diary_add` (`client.py` ~245-256) turns a connection failure after submission into exit 1
  with `details.outcome: "unknown"` and marks the export stale best-effort
  (`_mark_export_stale`, `client.py` ~117-124).
- `moviecache.py` has a per-process `_throttle` (~2 req/s) with injectable `sleep`/`clock`;
  `MovieCache.by_short_id` checks the shared `movies.letterboxd_lid` before the per-account
  `acct.short_ids` table.
- `export.py`: export cached 24 h (`MAX_AGE`, `is_fresh`), `mark_stale`/`_flagged_stale`,
  cross-platform file locking (`_lock`/`_unlock`/`_locked`: flock on POSIX, msvcrt on
  Windows), `read_watchlist(directory, resolver)` already parses `watchlist.csv`
  (`Date,Name,Year,Letterboxd URI`, film short links). `diary.csv` has entry short links and
  no "liked" column.
- `cli.py` requests `limit + 1` items for `watchlist list` and `diary list` (default 101) to
  compute `truncated`; `diary_list` also stops early at `--since`.
- `session.json` stores every cookie in the jar, but `_save_cookies()` runs only after a
  successful login, so cookies set or rotated later are not persisted. Letterboxd has not
  set `__cf_bm`/`cf_clearance` so far.
- Tests: `make_client(tmp_path, routes)` injects a `FakeSession`; unit tests never touch the
  network; live tests under `tests/live/` (`-m live`); `authed_client` in `tests/conftest.py`
  is function-scoped (`tmp_path`) and logs in per test; `test_live_readonly.py` (~line 32)
  calls `login()` explicitly; the write test's teardown reads the watchlist before removing.

## Development Approach
- **testing approach**: Regular (code first, then tests)
- complete each task fully before moving to the next
- make small, focused changes
- **CRITICAL: every task MUST include new/updated tests** for code changes in that task
  - tests are not optional - they are a required part of the checklist
  - write unit tests for new functions/methods
  - write unit tests for modified functions/methods
  - add new test cases for new code paths
  - update existing test cases if behavior changes
  - tests cover both success and error scenarios
- **CRITICAL: all tests must pass before starting next task** - no exceptions
- **CRITICAL: update this plan file when scope changes during implementation**
- run tests after each change: `uv run pytest`, `uv run ruff check`, `uv run ruff format --check`
- pacer unit tests never sleep for real: the pacer takes an injectable wall clock, monotonic
  clock, sleep and state directory

## Testing Strategy
- **unit tests**: required for every task (see Development Approach above). Pacer logic is
  tested with fake clocks and fake sleep; concurrency of the state file with two pacer
  instances over the same tmp directory (and one test with two real processes).
- **e2e tests**: no UI. The live suite (`uv run pytest -m live`) is updated in its own task and
  run manually after completion (see Post-Completion).

## Progress Tracking
- mark completed items with `[x]` immediately when done
- add newly discovered tasks with ➕ prefix
- document issues/blockers with ⚠️ prefix
- update plan if implementation deviates from original scope
- keep plan in sync with actual work done

## Solution Overview
- **Pacer** (`src/lbx/letterboxd/pacing.py`): a token bucket plus cooldown state in one JSON
  file under `config.cache_dir()` (`pacing.json`, guarded by `pacing.lock` through the
  cross-platform locking already in `export.py`, moved to a small shared helper). It is
  shared by every `lbx` process and every account, because Cloudflare judges the IP.
  Persisted timestamps use wall-clock time (`time.time`) so the state stays meaningful across
  reboots; the per-invocation waiting budget uses `time.monotonic`, which is immune to clock
  changes.
- **One choke point**: every Letterboxd HTTP request goes through `LetterboxdSession._send(
  method, url, kind, retry, **kw)`, which acquires the pacer, sends, classifies the outcome,
  reports it, applies the retry policy, and raises `BlockedError` itself for any throttle
  signal that survives (including HTTP 200 challenge pages), so no caller ever parses a
  challenge or reports it as exit 5. `_send` never lets curl follow redirects: it follows
  them itself (GET only, same limits as today), and each hop acquires the pacer. The three
  direct `session.get` calls in `client.py` move onto it. TMDB requests are not paced.
- **Throttle signals**: HTTP 403 or 429, a challenge page (`challenge_page`), and curl_cffi
  timeout or connection errors. A signal starts a cooldown that every process respects:
  30 s, doubling per consecutive strike up to 600 s; a `Retry-After` header (delay-seconds
  or HTTP-date; malformed values ignored) wins when it is longer, capped at 3600 s. While
  strikes remain the effective rate is halved; strikes are forgiven by elapsed time (one per
  5 quiet minutes), applied before every acquire and report.
- **Waiting budget**: `--max-wait SECONDS` (global CLI option) or `LBX_MAX_WAIT`, default 60,
  covers only waits caused by throttle signals (cooldowns and the waits before a retry).
  Ordinary pacing waits never count against it, so a cold `profile` or
  `recommend-candidates` run with hundreds of paced requests completes. When a cooldown is
  longer than the budget left, `lbx` raises `BlockedError` without sending anything.
  `--max-wait 0` means "never wait out a cooldown".
- **Accurate retry hints**: `BlockedError.details.retry_after_seconds` (int, rounded up) is the
  longest constraint that blocks the next attempt: cooldown, token refill, write spacing or
  the login limit. `BlockedError` keeps the existing `(message, details)` constructor.
- **Retry policy**:
  - page reads (GET) and the idempotent watchlist add/remove: one transport retry after the
    cooldown, if it fits the budget.
  - login and `diary add` (`/s/save-diary-entry`): never retried on a throttle signal or
    network failure.
  - separate and unchanged: `authed_request`'s one re-login and resubmit after an explicit
    logout response. That is safe for diary saves because a logged-out response means
    nothing was saved; it stays as it is, and the re-login itself goes through the login
    limit below.
- **Login limit**: the state file records login attempts per account key. A login is allowed
  when the last attempt is older than `LOGIN_INTERVAL` (300 s), or once per process when the
  cached session turned out to be expired (the re-login path). A second login inside one
  window, or a re-login right after a fresh login in the same process, raises `BlockedError`
  with `retry_after_seconds` instead of sending. The attempt is recorded before the POST.
- **Cookies**: `_save_cookies()` also runs after any successful authenticated request whose
  response changed the cookie jar (compared by name, domain, path and value), so cookies set
  or rotated later, Cloudflare's included, persist between runs.
- **After a successful write**, pacer reporting and every local cache update are best-effort,
  like `_mark_export_stale`: a local I/O error never turns a saved write into a failed
  command (it could prompt a duplicate diary entry).
- **Fewer requests**:
  - list cache (`src/lbx/listcache.py`): per-account JSON of the parsed watchlist and diary
    with `fetched_at` (data time), `generation` and `complete` (whether the whole list was
    read), TTL 15 minutes, read-modify-write under the shared lock.
    - write-through: `watchlist add` prepends and `watchlist remove` drops the movie;
      `diary add` drops the diary cache and the watchlist cache (logging a movie can remove it
      from the watchlist); a `diary add` with `outcome: "unknown"` drops the diary cache too.
    - each write bumps `generation`; a live fetch records the generation it started from and
      its result is discarded (not stored) if the generation changed meanwhile.
    - partial results: a read cut off at `n` items is stored with `complete: false` and
      serves any request for at most `n - 1` items (so `truncated` stays correct); a complete
      list serves any request.
    - `--since` reads stop early: they are stored only as a prefix (`complete: false`, with
      the date reached) and never as the complete diary; cache hits apply `--since` and the
      limit to the cached entries.
  - export-backed watchlist: after a list-cache miss and without `--refresh`, when the export
    is fresh (`is_fresh`) and not flagged stale (`_flagged_stale`), `watchlist.csv` exists,
    and every row resolves without network, `watchlist list` is answered from it. The export
    meta and CSV are read under the export lock, and short links resolve through a cache-only
    resolver that checks both `movies.letterboxd_lid` and `acct.short_ids`.
    `export.read_watchlist` is reused with that resolver. The diary is never read from the
    export (no "liked" column, and per-entry links would cost one lookup each).
  - freshness precedence: data with a newer `as_of` always wins. An export result is used
    only when its download time is newer than the newest list-cache `fetched_at`, and is
    cached with its original `as_of` (the export download time), never "now".
  - `--refresh` on `watchlist list` and `diary list` skips the list cache and the export.
  - list outputs gain `"source": "live" | "cache" | "export"` and `"as_of"`.
- **Live tests**: one login per run, all live requests paced through one session-scoped tmp
  pacing directory, each watchlist state check reads the pages once, cleanup removes first.

## Technical Details
- `pacing.json` (version 1):
  ```json
  {"version": 1, "tokens": 3.2, "refilled_at": 1766140000.0,
   "cooldown_until": 0.0, "strikes": 0, "last_signal_at": 0.0,
   "last_write_at": 0.0, "logins": {"<account key>": 1766139000.0}}
  ```
  The account key is the account directory name (`<prefix>-<sha12>`), never the raw
  username. A missing, unreadable or wrong-version file is treated as fresh state.
- Settings (environment, validated, `UsageError` on bad values):
  - `LBX_RATE`: sustained requests per second, default `1.0`, allowed `0.1`-`5`.
  - `LBX_BURST`: bucket size, default `4`, allowed `1`-`20`.
  - `LBX_MAX_WAIT` / `--max-wait`: default `60`, allowed `0`-`3600`.
  - fixed constants: write spacing 2 s, jitter 0-30% of one interval, cooldown 30 s doubling
    to 600 s, Retry-After cap 3600 s, strike forgiveness 300 s, login interval 300 s, list
    cache TTL 15 min.
- `Pacer` API (wall clock, monotonic clock, sleep and state dir injectable):
  - `acquire(kind: Literal["read", "write", "login"], *, budget: Budget, account: str | None,
    relogin: bool = False) -> None`: under the lock, apply forgiveness, then compute the
    pacing wait (tokens, write spacing) and the cooldown wait; pacing waits are slept without
    touching the budget; a cooldown wait is charged to `budget` and raises
    `BlockedError(msg, {"retry_after_seconds": n})` when it exceeds what is left; the login
    gate raises with the time until the window ends. Sleeps happen outside the lock.
  - `report(signal: bool, retry_after: float | None = None) -> None`: forgiveness first; on a
    signal, add a strike and extend `cooldown_until`.
  - `retry_after(kind, account) -> float`: the longest active constraint for error details.
- `Budget`: a small object created once per CLI invocation from `--max-wait`
  (`time.monotonic` based), carried on the session; `remaining()` and `charge(seconds)`.
- `parse_retry_after(value, now) -> float | None` in `pacing.py`: delay-seconds, HTTP-date,
  malformed -> `None`, negative -> 0.
- `LetterboxdSession._send` flow: acquire -> request with `allow_redirects=False` -> follow
  GET redirects hop by hop (each hop acquires) -> classify (signal or not) -> report ->
  if signal and `retry` and the cooldown fits the budget: wait and send once more -> if the
  final outcome is still a signal: raise `BlockedError` with `retry_after_seconds` -> return.
- Network exceptions that reach `cli.main` after retries also carry `retry_after_seconds`
  when a cooldown is active.
- `moviecache._throttle` is removed; lookups are paced by the shared pacer.

## What Goes Where
- **Implementation Steps** (`[ ]` checkboxes): code, tests and docs in this repo.
- **Post-Completion** (no checkboxes): running the live suite against the real account,
  watching agent sessions for remaining blocks, and tuning `LBX_RATE`/`LBX_BURST` defaults.

## Implementation Steps

### Task 1: Pacer core with shared on-disk state

**Files:**
- Create: `src/lbx/letterboxd/pacing.py`
- Create: `src/lbx/filelock.py`
- Modify: `src/lbx/export.py`
- Modify: `src/lbx/config.py`
- Create: `tests/test_pacing.py`

- [x] move the cross-platform `_lock`/`_unlock`/locked-file helper out of `export.py` into `src/lbx/filelock.py` and use it from `export.py` (behaviour and existing export lock tests unchanged)
- [x] add settings readers to `config.py`: `pacing_rate()`, `pacing_burst()`, `max_wait()` from `LBX_RATE`, `LBX_BURST`, `LBX_MAX_WAIT` with defaults and range validation (`UsageError`)
- [x] create `pacing.py` with `Budget`, `parse_retry_after` and the `Pacer` class: state file `pacing.json` + `pacing.lock` via `filelock`, load/modify/save with atomic replace, version check, fresh state on missing or corrupt files
- [x] implement `acquire`: forgiveness first, token-bucket refill from `refilled_at`, burst cap, halved rate while strikes remain, jitter, write spacing (pacing waits not charged to the budget), cooldown wait charged to the budget, `BlockedError(msg, {"retry_after_seconds": n})` when it exceeds the budget; sleep outside the lock
- [x] implement the login gate (per account key, 300 s window, one re-login per process allowed only for an expired cached session, attempt recorded before returning), `report` (forgiveness first, strikes, 30 s to 600 s cooldown, Retry-After cap 3600 s) and `retry_after` (longest active constraint)
- [x] write tests with fake clocks and sleep: burst then pacing, refill, jitter bounds, write spacing, pacing waits never charged to the budget, cooldown doubling and cap, Retry-After honoured and capped, elapsed-time forgiveness before acquire and before report, halved rate while striking, budget refusal with `retry_after_seconds`, `retry_after` picks the longest constraint (cooldown vs tokens vs write spacing vs login window), login gate including the single re-login, corrupt/missing/wrong-version state, settings validation
- [x] write `parse_retry_after` tests: delay-seconds, HTTP-date, past date, malformed, negative
- [x] write a concurrency test: two `Pacer` instances on one tmp dir share tokens and cooldown; one test with two real processes acquiring from the same dir never exceeds the burst
- [x] run tests - must pass before next task

### Task 2: Route every Letterboxd request through the pacer

**Files:**
- Modify: `src/lbx/letterboxd/session.py`
- Modify: `src/lbx/letterboxd/client.py`
- Modify: `tests/conftest.py`
- Modify: `tests/test_letterboxd_core.py`
- Modify: `tests/test_watchlist.py`
- Modify: `tests/test_diary.py`
- Modify: `tests/test_export.py`

- [x] add `LetterboxdSession._send(method, url, *, kind, retry, **kw)` and `pacer`/`budget` constructor parameters on the session (the default builds a real `Pacer` on `config.cache_dir()` and a `Budget` from `config.max_wait()`)
- [x] in `_send`: disable curl redirects and follow GET redirects hop by hop through the pacer (POSTs keep never following); classify throttle signals (403, 429, `challenge_page`, curl_cffi timeout/connection errors); parse `Retry-After`; report; apply the retry policy; raise `BlockedError` with `retry_after_seconds` centrally for any signal that survives, including HTTP 200 challenge pages
- [x] move warm-up, `get`, `login` (kind `login`, never retried, `relogin=True` on the expired-session path), `post_json` (kind `write`) and the three direct `session.get` calls in `client.py` onto `_send`; `/s/save-diary-entry` gets `retry=False`; keep `authed_request`'s logout re-login and resubmit unchanged and document why it is safe
- [x] call `_save_cookies()` after successful authenticated requests that changed the cookie jar
- [x] make pacer reporting after a successful write best-effort (a local error is swallowed, like `_mark_export_stale`)
- [x] give `make_client` a no-wait pacer (fake clocks and sleep, tmp state dir) so the tests built on it stay fast and offline (done through an autouse fixture patching `default_pacer`, plus `no_wait_pacer` in conftest)
- [x] update the existing immediate re-login tests in `test_letterboxd_core.py`, `test_watchlist.py`, `test_diary.py` and `test_export.py` to the new rule: an expired cached session still re-logs in once; a re-login right after a fresh login in the same process is refused with exit 6
- [x] write tests: a 429 then 200 GET is retried once and succeeds; a second signal raises `BlockedError` with `retry_after_seconds`; a `Retry-After` header (both forms, malformed) drives the cooldown through `_send`; a timeout is a signal and retried for reads; a 200 challenge on warm-up, search, an authed page, login and a JSON write raises `BlockedError`, never exit 5 and never parsed; each redirect hop acquires the pacer; login and diary save are never retried on signals; the diary save is still resubmitted once after an explicit logout response; watchlist add retries once; a cooldown longer than the budget fails before any request is sent; cookies rotated after login are saved; a local pacer error after a successful write does not fail the command
- [x] run tests - must pass before next task

### Task 3: CLI budget option and network-error details

**Files:**
- Modify: `src/lbx/cli.py`
- Modify: `src/lbx/moviecache.py`
- Modify: `tests/test_cli.py`
- Modify: `tests/test_moviecache.py`

- [x] add the global `--max-wait SECONDS` option (overrides `LBX_MAX_WAIT`) and pass one `Budget` into every client the CLI builds
- [x] make `cli.main` add `retry_after_seconds` to exit-6 errors raised from network exceptions when a cooldown is active
- [x] remove `moviecache._throttle` and its per-process pacing; lookups now rely on the shared pacer
- [x] write tests: with a seeded cooldown, `--max-wait 0` fails fast with exit 6 and `retry_after_seconds` and sends nothing; with tokens available, `--max-wait 0` still succeeds; a long run of paced requests does not exhaust the budget; invalid `--max-wait`/`LBX_RATE`/`LBX_BURST` exit 2; error JSON shape unchanged apart from the new detail
- [x] update the moviecache tests that asserted per-process throttling
- [x] run tests - must pass before next task

### Task 4: List cache with write-through

**Files:**
- Create: `src/lbx/listcache.py`
- Modify: `src/lbx/models.py`
- Modify: `src/lbx/letterboxd/client.py`
- Modify: `src/lbx/cli.py`
- Create: `tests/test_listcache.py`
- Modify: `tests/test_watchlist.py`
- Modify: `tests/test_diary.py`

- [x] add `Movie.from_dict` / `DiaryEntry.from_dict` mirroring `to_dict`
- [x] create `listcache.py`: per-account `lists/watchlist.json` and `lists/diary.json` with `fetched_at`, `generation`, `complete` (and the `--since` date reached for diary prefixes), TTL 15 minutes, read-modify-write under `filelock`, atomic replace, corrupt file treated as a miss
- [x] serve reads from the cache: complete lists serve any request; partial lists cut off at `n` serve requests for at most `n - 1` items; `--since` and the limit are applied to cached entries; `--since` reads are stored only as prefixes, never as complete
- [x] store live reads only when the cache `generation` is unchanged since the fetch started
- [x] write-through, all best-effort after a successful write: `watchlist add` prepends, `watchlist remove` drops, `diary add` drops the diary and watchlist caches, a `diary add` with `outcome: "unknown"` drops the diary cache; every write bumps `generation`
- [x] add `--refresh` to `watchlist list` and `diary list`, and `source` + `as_of` to their JSON output
- [x] write tests: cache hit sends no request; expiry refetches; `--refresh` bypasses; write-through after add/remove (including adding a movie already cached); diary add clears both caches; unknown-outcome diary add clears the diary cache; a `--since` read followed by an unrestricted read fetches again; a 101-item default read serves a later default read; a fetch superseded by a concurrent write is not stored; a failing cache write after a successful remote write does not fail the command; corrupt cache file; output fields
- [x] run tests - must pass before next task

### Task 5: Zero-cost export-backed watchlist reads

**Files:**
- Modify: `src/lbx/export.py`
- Modify: `src/lbx/moviecache.py`
- Modify: `src/lbx/letterboxd/client.py`
- Modify: `tests/test_export.py`
- Modify: `tests/test_moviecache.py`
- Modify: `tests/test_watchlist.py`

- [x] add a cache-only short-link lookup to `MovieCache` covering both `movies.letterboxd_lid` and `acct.short_ids` (no network)
- [x] add an export check that, under the export lock, confirms `is_fresh`, not `_flagged_stale`, and that `watchlist.csv` exists, then reads it with `export.read_watchlist` and the cache-only resolver, reporting whether every row resolved
- [x] in `watchlist_list`, after a list-cache miss and without `--refresh`: answer from the export only when every row resolved and its download time is newer than the newest list-cache `fetched_at`; output `source: "export"`, `as_of` = export download time, newest added first; store it in the list cache with that original `as_of`
- [x] otherwise fall back to live pages exactly as before
- [x] write tests: fully resolved fresh export serves with zero requests; a mapping known only in the shared movies table still counts as resolved; one unresolved short link falls back to live; stale-flagged, old or missing-CSV exports fall back; an export older than a recent `--refresh` result is not used; cached export results keep their original `as_of`; order newest first; the diary never uses the export
- [x] run tests - must pass before next task

### Task 6: Gentler live tests

**Files:**
- Modify: `tests/conftest.py`
- Modify: `tests/live/test_live_readonly.py`
- Modify: `tests/live/test_live_write.py`

- [x] make the live clients session-scoped with `tmp_path_factory`: one tmp account dir and one tmp pacing dir, shared by `public_client` and `authed_client`; one login per run; replace the explicit `login()` in `test_live_readonly.py` with session reuse
- [x] in the write test, fetch the watchlist pages once per state check and run the raw scan and the parser on the same HTML
- [x] restructure the write test's teardown to attempt the removal first, then verify; on any cleanup failure (block, timeout, exhausted budget) report the slug that may remain on the watchlist
- [x] add a live check that reports whether `__cf_bm` or `cf_clearance` is set and, if so, that it is present in `session.json` after a later request (informational, never failing)
- [x] run the unit suite (live tests are run manually, see Post-Completion)

### Task 7: Verify acceptance criteria
- [x] verify all requirements from Overview are implemented
- [x] verify edge cases are handled (corrupt state, concurrent processes, budget 0, Retry-After forms, cooldown longer than budget, superseded fetches, unknown-outcome diary add)
- [x] run full test suite: `uv run pytest`
- [x] run `uv run ruff check` and `uv run ruff format --check`
- [x] verify every new branch in `pacing.py`, `listcache.py` and `_send` is covered by a test

### Task 8: [Final] Update documentation
- [x] update README.md: rate limiting and backoff, `LBX_RATE`, `LBX_BURST`, `LBX_MAX_WAIT`, `--max-wait` (covers only throttle waits), `--refresh`, `source`/`as_of`, `retry_after_seconds`
- [x] update AGENTS.md: run `lbx` commands one at a time, honour `retry_after_seconds` on exit 6, prefer cached reads, never loop on login failures, and after a `diary add` with `outcome: "unknown"` run `lbx diary list --refresh` before retrying
- [x] update CLAUDE.md design notes: single `_send` choke point (redirects followed through it, challenges raised there), shared pacer state, budget covers throttle waits only, which requests retry, no evasion
- [x] move this plan to `docs/plans/completed/` (done by the harness after reviews)

## Post-Completion
*Items requiring manual intervention or external systems - no checkboxes, informational only*

**Manual verification**:
- run `uv run pytest -m live -v` (and once with `LBX_LIVE_WRITE=1`) against the real account;
  expect no 403/429/timeouts, and the watchlist restored to its starting state
- run a realistic agent sequence (`watchlist list`, `diary list`, `profile`,
  `recommend-candidates`, one `watchlist add` + `remove`) back to back and confirm no blocks
- check the live cookie report for `__cf_bm`; if Cloudflare sets it, confirm it survives in
  `session.json` between runs
- tune the `LBX_RATE`/`LBX_BURST` defaults if blocks still appear or pacing feels slow
