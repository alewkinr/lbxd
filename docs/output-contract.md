# Output contract

What a program that calls `lbx` can rely on. From 1.0 on, a breaking change to anything on this
page needs a new major version. Before 1.0 it can still change; `CHANGELOG.md` lists every change.

## Stability

These are breaking changes: removing or renaming a command, an option, a field or an error code;
changing a field's type or meaning; changing an exit code; making an optional argument required.

These are not: a new command, a new option, a new field, a new key in `details`, a different
`message` text. Ignore fields you do not know, and never parse `message`.

The output carries no schema version. `lbx --version` identifies the contract.

## Every command

A command prints one JSON object on one line and never prompts.

| | Success | Failure |
| --- | --- | --- |
| Exit code | 0 | 1 to 7 |
| stdout | the object, with `"status": "ok"` | empty |
| stderr | empty | the object, with `"status": "error"` |

`--version` and `--help` print plain text. `LBX_DEBUG=1` adds stack frames on stderr before the
error object, which is then the last line.

## Commands

Every success object also has `status`. `MOVIE` is a slug or a Letterboxd URL.

| Command | Options | Fields |
| --- | --- | --- |
| `search QUERY` | `--page-size` (10), `--page-token` | `movies`: list of Movie, `next_page_token` |
| `movie MOVIE` | `--tmdb` | `movie`: Movie |
| `watchlist list` | `--page-size` (100), `--page-token`, `--refresh` | `movies`: list of Movie, `next_page_token` |
| `watchlist add MOVIE` | | `movie`: Movie |
| `watchlist remove MOVIE` | | `movie`: Movie |
| `diary list` | `--since`, `--page-size` (100), `--page-token`, `--refresh` | `entries`: list of Diary entry, `next_page_token` |
| `diary add MOVIE` | `--date` (today), `--rating`, `--liked`, `--rewatch` | the fields of a Diary entry |
| `export` | `--force` | `path`, `downloaded_at`, `cached`, `stale`, `files` |
| `profile` | | the fields of a Profile |
| `recommend-candidates` | `--page-size` (20), `--page-token` | `candidates`: list of Candidate, `next_page_token` |

The global option `--max-wait SECONDS` goes before the command.

An empty watchlist or diary is a success; a search without results is exit 4.

### Paging

The four list commands page the way Google's [AIP-158](https://google.aip.dev/158) describes.

- `next_page_token` is always present. While it is not empty, repeat the command with
  `--page-token` set to it to get the next page. Empty means the end.
- A page holds at most `--page-size` items. It can hold fewer, even none, before the end: only the
  empty token marks the end.
- A token is opaque: do not build, change or store it. Its format can change in any release.
- A token belongs to the command, query and `--since` that produced it. `--page-size` may change
  between pages.
- Items added or removed between two calls do not make other items repeat or disappear. If `lbx`
  cannot find its place in the changed list, it refuses the token.
- A refused token is exit 2 with `details.variable` equal to `"--page-token"`: start again without
  the token.
- `search` ends at the first results page of Letterboxd, which can have more. Use a more exact query.

## Records

### Movie

```json
{"slug": "seven-samurai", "title": "Seven Samurai", "year": 1954,
 "directors": ["Akira Kurosawa"], "url": "https://letterboxd.com/film/seven-samurai/",
 "letterboxd_id": "51716", "tmdb_id": 346}
```

- `year`, `url` and `letterboxd_id` can be `null`. `directors` can be empty: `watchlist list` never
  fills it. `letterboxd_id` can be `null` in `watchlist list` when the list came from the export.
- `slug` is `null` only for a candidate that Letterboxd does not know.
- `tmdb_id` is present only for `movie --tmdb`, and only when Letterboxd has the id.

### Diary entry

```json
{"movie": {"slug": "seven-samurai", "...": "..."}, "watched_on": "2024-05-12",
 "rating": 4.5, "liked": true, "rewatch": false}
```

`rating` is 0.5 to 5.0, or `null` when unrated. `diary add` returns the `--rating` it was given, so
`--rating 0` (unrated) comes back as `0`.

### Profile

```json
{"counts": {"watched": 812, "rated": 640, "diary_entries": 590, "rewatches": 41,
            "watchlist": 120},
 "rating_distribution": {"0.5": 3, "4": 120, "4.5": 80, "5": 31},
 "average_rating": 3.71,
 "top_rated": [{"slug": "seven-samurai", "title": "Seven Samurai", "year": 1954,
                "rating": 5.0}],
 "recent_watches": [{"slug": "ran", "title": "Ran", "year": 1985,
                     "watched_on": "2026-12-01", "rating": 4.5, "rewatch": false}],
 "top_directors": [{"director": "Akira Kurosawa", "movies": 12}]}
```

`top_rated` and `recent_watches` hold at most 20 items, `top_directors` at most 10.
`average_rating` is `null` without ratings. In the two movie lists `slug`, `year` and the `rating`
of a watch can be `null`.

### Candidate

```json
{"movie": {"slug": "yojimbo", "title": "Yojimbo", "year": 1961, "...": "..."},
 "tmdb_id": 11878, "overview": "...", "genres": ["Action"], "vote_average": 8.0,
 "because_of": ["seven-samurai"], "letterboxd_match": true, "on_watchlist": false}
```

`because_of` holds the slugs of your movies that led to the candidate. With
`"letterboxd_match": false` the movie has no slug and cannot be added to the watchlist.
`vote_average` can be `null`.

### Export

`path` is the directory with the extracted CSV files and `files` their names. `downloaded_at` is an
ISO 8601 time. `cached` is `true` when no download was needed. `stale` is `true` when the account
changed while the download was in flight.

## Errors

```json
{"status": "error", "error": {"code": "blocked", "message": "...", "details": {}}}
```

| Exit | `code` | Meaning |
| --- | --- | --- |
| 1 | `unexpected` | unexpected error, or a `diary add` with an unknown outcome |
| 2 | `usage` | wrong arguments or settings |
| 3 | `auth` | missing credentials or a failed login |
| 4 | `not_found` | no search results, or an unknown movie |
| 5 | `upstream_changed` | expected markup or fields are missing; `lbx` needs a fix |
| 6 | `blocked` | blocked, rate-limited or a network failure |
| 7 | `rejected` | Letterboxd rejected the action |

`details` is always an object and can be empty. These keys are part of the contract; any other key
is a debugging aid.

| Key | When | Meaning |
| --- | --- | --- |
| `retry_after_seconds` | exit 6, when known | whole seconds to wait before the next `lbx` call |
| `outcome` | exit 1 from `diary add` | `"unknown"`: the entry may have been saved, so check before retrying |
| `messages` | exit 7 | list of the messages Letterboxd gave; an item is text or an object |
| `variable` | exits 2 and 3, when a variable is the cause | the environment variable or option to fix |
