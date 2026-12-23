---
worth: yes
where: src/lbx/cli.py
added: 2026-12-23
---
# warn that a large list read takes a while

Lists are read from Letterboxd at about one request per second, so a large read makes the caller wait with
no sign of why. Warn when `--page-size` is 100 or more, or when `diary list --since` is more than one year in
the past. The message says that the read can take a while and how to make it shorter.

To decide:

- Where the warning goes. The output contract allows one JSON object and an empty stderr on success. A
  `warnings` field keeps to it but arrives after the wait. A line on stderr arrives in time but changes the
  contract. The `--help` text and the skill can say it before the command runs.
- The threshold. 100 is the default page size of `watchlist list` and `diary list`, so "100 or more" warns on
  every plain call. Either warn above 100 or lower the default.
- Whether to stay silent when the list cache or the export answers, because then there is no wait.

It touches the output contract, so settle it before 1.0. Related: `cheaper-later-pages`. Raised in the review
of PR #5.
