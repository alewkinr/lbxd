---
worth: yes
where: AGENTS.md:1
added: 2026-12-23
---
# merge AGENTS.md and CLAUDE.md

The two files serve different readers. `AGENTS.md` says how to use `lbx`, which `skills/lbx/SKILL.md` now
covers too (PR #4). `CLAUDE.md` says how to develop it. An agent that reads only `AGENTS.md` never sees the
project conventions, and the usage rules now live in two places that can drift.

Suggested shape: `AGENTS.md` holds the conventions and design notes from `CLAUDE.md`, `CLAUDE.md` becomes a
one-line `@AGENTS.md` import, and the usage rules live only in the skill, linked from `AGENTS.md`.

Before deleting the old usage rules, move what the skill does not say yet:

- never loop on login failures, including an exit 6 login-limit wait: repeated logins get the IP flagged;
- do not log the same viewing twice, even when the first `diary add` succeeded;
- writes made through `lbx` refresh the export automatically.

`freeze-output-contract` names `AGENTS.md` as one of the places the contract lives; update it too.
