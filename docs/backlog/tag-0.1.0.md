---
worth: yes
where: .github/workflows/release.yml
added: 2026-12-20
---
# tag 0.1.0

The changelog has the release date and the publisher is registered on PyPI. Finish `publish-to-homebrew` steps
1 to 4 first: the first release goes to PyPI and Homebrew together. Then push the tag `v0.1.0` on `main`, and
the workflow publishes to both. If the tag goes out on a later day, correct the date in `CHANGELOG.md` first.
Remove this item when `uvx lbxd --version` works.

Tag each release from here on, ending with `v1.0.0` once the 1.0 blockers in this backlog are closed.
