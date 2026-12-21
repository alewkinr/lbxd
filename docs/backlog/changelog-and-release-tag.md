---
worth: yes
where: pyproject.toml:7
added: 2026-12-20
---
# add a changelog and tag releases after 0.0.1

`pyproject.toml` still says `version = "0.0.1"`, and the `v0.0.1` tag points at the first commit, so the
anti-throttling merge (PR #1) is in no release. There is no CHANGELOG.

Start a CHANGELOG with an entry for the pacer, backoff, login gate, list cache and `--max-wait`. Bump the
version, and tag each release from here on, ending with `v1.0.0` once the 1.0 blockers in this backlog
are closed.
