---
worth: maybe
where: src/lbxd/cli.py
added: 2026-12-24
---
# page the diary by entry id

A `diary list` page token marks its place by movie, date and order. When the same movie is logged more than
once on one day and one of those entries is added or removed between two pages, an entry can repeat or be
skipped. The README names this exception.

The diary page has a `data-viewing-id` per row. Parse it into `DiaryEntry`, keep it in the list cache and use it
as the paging key, without adding it to the output. Entries cached without the id must count as a miss. The
fixture sanitizer sets the id to zero, so the test fixtures need distinct made-up ids.
