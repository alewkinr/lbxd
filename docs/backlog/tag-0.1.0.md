---
worth: yes
where: .github/workflows/release.yml
added: 2026-12-20
---
# tag 0.1.0

Everything is ready: the changelog has the release date, the release workflow is in `main` and the publisher is
registered on PyPI. Push the tag `v0.1.0` on `main`. The workflow then publishes `lbxd` to PyPI. If the tag goes
out on a later day, correct the date in `CHANGELOG.md` first. Remove this item when `uvx lbxd --version` works.

Tag each release from here on, ending with `v1.0.0` once the 1.0 blockers in this backlog are closed.
