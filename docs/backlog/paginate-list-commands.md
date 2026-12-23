---
worth: yes
where: src/lbx/cli.py:79
added: 2026-12-23
---
# add regular pagination to the list commands

`watchlist list` and `diary list` only take `--limit` and report `truncated`. To see more items an agent
must raise the limit and read the whole list again. Add regular pagination, so that it can ask for the next
page only.

To decide: page number or cursor, and how a page stays consistent when the list changes between calls.
Update the README and `skills/lbx/SKILL.md` with the change. It changes the output contract, so settle it
before `freeze-output-contract`. Raised in the review of the agent skill.
