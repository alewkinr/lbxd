---
worth: yes
where: src/lbx/output.py:11
added: 2026-12-23
---
# unify the status values

Successful commands return different `status` values: `ok` for reads, `added` and `removed` for the watchlist,
`logged` for the diary. An agent has to learn each one, although exit code 0 already means success. Use one
consistent set for all commands.

To decide: the final set, for example `ok` and `error` only, and whether writes name the action in a separate
field. Update the README and `skills/lbx/SKILL.md` with the change. It changes the output contract, so settle
it before `freeze-output-contract`. Raised in the review of the agent skill.
