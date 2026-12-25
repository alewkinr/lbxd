# lbxd project conventions

Agent-oriented Letterboxd CLI (Python >= 3.12, `src/lbxd`, Typer). Use `uv` for everything:
`uv sync`, `uv run pytest`, `uv run ruff check`, `uv run ruff format --check`.

This file is for working on `lbxd`. To use `lbxd` as a tool, read [skills/SKILL.md](skills/SKILL.md).

- Output contract: each command emits one JSON object via `lbxd.output.emit` (stdout, exit 0)
  or raises an `LbxdError` subclass (stderr JSON, exit code from the class). Never print
  anything else, never prompt, never put secrets or full response headers in output.
  `README.md` is the authority on fields and exit codes, pinned by
  `tests/test_contract.py`. A change to it also goes into `CHANGELOG.md` and the skill.
  An error message says what went wrong and what to fix, naming the variable or option; the only
  promised `details` key is `retry_after_seconds`.
- Layering: the `letterboxd/` package is the only code that knows Letterboxd URLs and HTML (`urls`,
  `parsers`, `session`, `client`); parsers are pure functions tested against fixtures. `cli.py` commands stay thin.
- Paging: every command that returns a list takes `--page-size` and `--page-token` and returns
  `next_page_token`, through `lbxd.paging.PageRequest`. Put every argument that selects or orders
  the items into its query.
- Naming: say "movie" everywhere (commands, JSON, modules, comments). Only Letterboxd's own
  URL paths and payload fields (`/film/`, `filmId`) keep "film".
- Credentials come from `LBXD_USERNAME`, `LBXD_PASSWORD`, `TMDB_API_KEY` only (`TMDB_API_KEY`
  may be a v3 API key or a v4 read access token; see `tmdb.py`). Caches are per
  account under `accounts/<username>-<hash>/`; `movies.sqlite` is shared public data.
  Request pacing is tuned by `LBXD_RATE`, `LBXD_BURST` and `LBXD_MAX_WAIT` (see `config.py`).
- Search must use `impersonate="chrome"`; session requests use `firefox133`.
- Tests: `uv run pytest` never touches the network (fake session/resolver/TMDB injected,
  `make_client`, `make_movie_cache`, `make_tmdb` are patched in CLI tests). Live checks are
  under `tests/live/` and run only with `-m live`. Logged-in fixtures go through
  `scripts/sanitize_fixture.py`; non-captures carry `"_synthetic": true`. The hygiene test
  scans every fixture.
- Diary add posts JSON to the site API (`/api/v0/production-log-entries`, CSRF in `X-CSRF-TOKEN`,
  movie as its LID from the sidebar), not the HTML form action `/s/save-diary-entry` (404).
  Verified live on 2026-12-20; `save_diary_ok.json` is still a synthetic response.
- Release: put the date in `CHANGELOG.md`, then push a tag `v<version>` that matches `pyproject.toml`.
  `.github/workflows/release.yml` builds and tests the Homebrew formula on macOS, then publishes to PyPI
  (trusted publishing) and pushes the formula to `alewkinr/homebrew-tap`. A manual run only tests.
- `scripts/homebrew_formula.py` generates the formula from `uv.lock`: never edit it in the tap. When
  `curl_cffi` is updated, its libcurl-impersonate version must match Homebrew's `curl-impersonate`.
- Keep the MIT attribution for ported scraping logic in `LICENCE`, the README and the
  module docstrings that port it.

## Design notes

- The `live` marker and the `public_client`/`authed_client` fixtures live in
  `tests/conftest.py`: a second conftest under `tests/live/` broke `from conftest import`.
- `recommend_candidates` ranks all candidates first, then maps them to Letterboxd lazily
  until the page is full; TMDB details are fetched only for returned candidates.
- A later `watchlist list` or `diary list` page starts at the site page where the token's item should
  be (`_read_from_token`), re-reading that one page to notice changes, and falls back to the top. It is
  not stored: the list cache holds only a prefix of a list.
- The movie cache keeps negative results in a separate `misses` table (30-day TTL) and
  every resolved boxd.it short id in `short_ids` (diary rows carry entry ids, not film ids).
- `resolve_tmdb_id` requests the trailing-slash `/tmdb/<id>/` and treats "no redirect" as
  no match.
- Logged-out detection is positive only (login redirect, JSON `must.be.logged.in`; the export's
  login form; the sidebar's `panel-signin`): a page that merely lacks expected markup is
  `UpstreamChangedError`, never a re-login. Never key on a sign-in form in an ordinary page:
  every Letterboxd page embeds one, and the resulting re-login storm gets the account blocked.
- Unexpected exceptions report only their type (exit 1; network errors exit 6) so URLs and
  tokens never reach output; `LBXD_DEBUG=1` adds the stack frames (never exception messages).
- POSTs (login, writes) never follow redirects: a 307/308 would replay credentials/body at the target.
- A diary write that ends in a connection failure, a 5xx answer or an unreadable success is exit 1 with the code
  `unknown_outcome`, not a retryable exit 6. A throttled 503 stays exit 6.
- Every Letterboxd request goes through `LetterboxdSession._send`: it paces, follows GET
  redirects itself (each hop paced) and raises `BlockedError` for challenges and 403/429, so
  callers never parse challenge pages. Never call `session.get`/`post` directly.
- Pacer state (`pacing.json` + lock, token bucket, cooldown, strikes, login times) is shared
  by all processes and accounts. `--max-wait`/`LBXD_MAX_WAIT` budgets throttle waits only;
  pacing waits are free.
- Retries: page GETs and watchlist add/remove retry once after a cooldown that fits the
  budget; login and `diary add` never retry on a throttle signal or network failure.
- Anti-throttling means pace, back off and report `retry_after_seconds`; no evasion (no proxies,
  rotating IPs or challenge solving).
