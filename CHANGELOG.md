# Changelog

Notable changes to `lbx`, newest first. Versions follow [semantic versioning](https://semver.org);
before 1.0 a minor version can break the output contract
([README.md](README.md#stability)).

## 0.1.0 (unreleased)

### Breaking changes

- `status` is `ok` for every successful command. `watchlist add`, `watchlist remove` and `diary add`
  returned `added`, `removed` and `logged` before.
- `--page-size` replaces `--limit` on `search`, `watchlist list`, `diary list` and
  `recommend-candidates`, and `next_page_token` replaces `truncated`.
- `error.details` no longer has `outcome`, `variable` and `messages`. `error.message` names what to fix
  and gives the reason of Letterboxd, and an unknown `diary add` result has the code `unknown_outcome`,
  now also after a server error (HTTP 5xx).

### Added

- `--page-token` on the same four commands gets the next page, after Google's AIP-158.
- Pacing: every Letterboxd request goes through one limiter shared by all `lbx` processes. Tune it
  with `LBX_RATE` and `LBX_BURST`.
- Backoff: a throttle signal starts a shared cooldown, 30 s doubling up to 10 minutes. Page reads and
  watchlist writes retry once after it.
- `--max-wait` and `LBX_MAX_WAIT` limit the time spent waiting out a cooldown.
- `error.details.retry_after_seconds` on throttling errors.
- Login gate: at most one login per account in 5 minutes.
- List cache: `watchlist list` and `diary list` reuse a read for 15 minutes, and `lbx` writes update
  it. A fresh export can also answer `watchlist list`. `--refresh` reads from Letterboxd.
- An agent skill in `skills/lbx/`.
- `--help`, the README and the skill say how long a large list read takes.
- Shell completion of commands and options: `--install-completion` and `--show-completion`.
- The README documents every output field, error and stability rule, and tests pin them.

### Fixed

- `diary add` creates entries again, through the site's log-entry API.

## 0.0.1 (2026-12-18)

First version: search, movie pages, watchlist, diary, data export, taste profile and TMDB candidates.
