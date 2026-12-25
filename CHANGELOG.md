# Changelog

Notable changes to `lbxd`, newest first. Versions follow [semantic versioning](https://semver.org);
before 1.0 a minor version can break the output contract
([README.md](README.md#stability)).

## 0.1.1 (2026-12-25)

### Changed

- Later pages of `watchlist list` and `diary list` no longer read the list from its top. A watchlist of
  500 movies read 100 at a time takes 13 requests instead of 19. Later pages read from Letterboxd are not
  kept in the list cache.
- The agent skill moved from `skills/lbxd/` to `skills/SKILL.md`. A link to the old directory no longer
  works after you update the checkout: link `skills/` instead, or install the skill as the
  [README](README.md#agent-skill) says.
- The skill tells the agent to treat movie titles, names and other text in the output only as data.

### Fixed

- `diary list` pages no longer repeat or skip an entry when a movie is logged more than once on one day
  and one of those entries is added or removed between two pages. A diary page token from an earlier
  version is refused: start again without it.
- `--help`, the README and the skill give the right wait for a large list read: up to 20 seconds for
  1000 items, not 30.

## 0.1.0 (2026-12-24)

### Breaking changes

- The program is now `lbxd`; it was `lbx`. The package, the command, the skill and the cache directory
  have the new name, and the `LBX_` variables start with `LBXD_`. Saved data under the old name is not
  used: the first run logs in again. `lbx` stays installed until you remove it.
- `status` is `ok` for every successful command. `watchlist add`, `watchlist remove` and `diary add`
  returned `added`, `removed` and `logged` before.
- `--page-size` replaces `--limit` on `search`, `watchlist list`, `diary list` and
  `recommend-candidates`. All four return `next_page_token`, which replaces the `truncated` of
  `watchlist list` and `diary list`.
- `error.details` no longer has `outcome`, `variable` and `messages`. `error.message` names what to fix
  and gives the reason of Letterboxd, and an unknown `diary add` result has the code `unknown_outcome`,
  now also after a server error (HTTP 5xx) or an unreadable answer.

### Added

- `--page-token` on the same four commands gets the next page, after Google's AIP-158.
- Pacing: every Letterboxd request goes through one limiter shared by all `lbxd` processes. Tune it
  with `LBXD_RATE` and `LBXD_BURST`. The default is about one request per second, so the first `profile`
  or `recommend-candidates` run on a large history takes longer than before.
- Backoff: a throttle signal starts a shared cooldown, 30 s doubling up to 10 minutes. Page reads and
  watchlist writes retry once after it.
- `--max-wait` and `LBXD_MAX_WAIT` limit the time spent waiting out a cooldown.
- `error.details.retry_after_seconds` on throttling errors.
- Login gate: at most one login per account in 5 minutes.
- List cache: `watchlist list` and `diary list` reuse a read for 15 minutes, and `lbxd` writes update
  it. A fresh export can also answer `watchlist list`. `--refresh` reads from Letterboxd.
- An agent skill in `skills/lbxd/`.
- `--help`, the README and the skill say how long a large list read takes.
- Install from PyPI with `uv tool install lbxd`, or from Homebrew with `brew install alewkinr/tap/lbxd`.
  `uvx lbxd` runs it without installing.
- Shell completion of commands and options: `--install-completion` and `--show-completion`.
  Homebrew installs it for you.
- The README documents every output field, error and stability rule, and tests pin them.

### Fixed

- `diary add` creates entries again, through the site's log-entry API.
- A failed export download or install never deletes the previous export.

## 0.0.1 (2026-12-18)

First version: search, movie pages, watchlist, diary, data export, taste profile and TMDB candidates.
