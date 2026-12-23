---
worth: yes
where: src/lbx/output.py:14
added: 2026-12-23
---
# drop outcome and variable from the error details

`error.details.outcome` and `error.details.variable` make the contract larger than it has to be. Remove both,
and let `error.message` say what went wrong and what to do about it, with a different text for each situation.

Most messages already do: a missing variable is named, a refused page token says to start again without
`--page-token`, and an unknown diary result says to check `lbx diary list --refresh` first. Still to fix:
"Invalid username for cache path" does not name `LBX_USERNAME`. Go through the other messages in the same way.

To decide:

- How a caller recognises an unknown diary result. It shares exit 1 and the code `unexpected` with every other
  unexpected error, and a blind retry can log the movie twice. The message alone is enough for an agent that
  reads it; a code of its own, for example `unknown_outcome`, is safer for a script.
- The rule "never parse `message`" in the README. Agents would now act on the text, so say that it is meant to
  be read, while its wording can change.
- Whether `messages` (exit 7) can also move into the message. `retry_after_seconds` is a number to wait for, so
  it stays.

Update the README, `AGENTS.md`, `skills/lbx/SKILL.md`, the changelog and the tests with the change. It changes
the output contract, so do it before 1.0. Raised in the review of PR #5.
