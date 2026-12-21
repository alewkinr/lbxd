---
worth: yes
added: 2026-12-20
---
# document and freeze the JSON output contract for 1.0

1.0 promises agents that command names, options, JSON fields and exit codes stay stable. Today the
contract is spread across the README, AGENTS.md and the code (`lbx.output.emit`, the `LbxError`
subclasses, `status`/`source`/`as_of`, `details.retry_after_seconds`, `details.outcome`).

Write it down in one place: each command's output fields, the error shape and every exit code. Decide
whether the output carries a schema version so a later breaking change can be detected. Blocks 1.0.
