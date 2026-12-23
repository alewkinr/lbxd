---
worth: yes
where: src/lbx/cli.py:134
added: 2026-12-23
---
# remove source and as_of from the list output

`watchlist list` and `diary list` return `source` (`live`, `cache`, `export`) and `as_of`. The agent does not
need them, and the agent skill no longer mentions them. Remove both from the output of the two commands,
the tests and the README.

Without them the output no longer shows that a list came from saved data; `--refresh` stays the way to force
a live read. It changes the output contract, so do it before `freeze-output-contract`. Raised in the review
of the agent skill.
