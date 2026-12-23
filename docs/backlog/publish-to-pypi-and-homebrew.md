---
worth: yes
added: 2026-12-23
---
# publish lbxd to PyPI and Homebrew

People should install `lbxd` with `uv tool install lbxd` (or run `uvx lbxd`) and with
`brew install alewkinr/tap/lbxd`. Nothing is published yet, and PyPI does not reserve the name before the first
release.

1. Add the workflow below as `.github/workflows/release.yml`. The cloud session that wrote it was not allowed
   to push workflow files. It has not run yet.
2. Decide whether the GitHub repository goes public and is renamed to `lbxd`. Do it before step 3: the
   publisher names the repository.
3. On PyPI, add a pending trusted publisher: project `lbxd`, the repository, workflow `release.yml`,
   environment `pypi`.
4. Release 0.1.0 (see `tag-0.1.0`), which publishes it. Then put `uv tool install lbxd` in the README and the
   release steps in `AGENTS.md`.
5. Create the public repository `alewkinr/homebrew-tap` with a formula that installs the PyPI release. The risk
   is `curl_cffi`, which has compiled code: the `yt-dlp` formula of Homebrew shows how to build it against
   `curl-impersonate`. Test the formula on a Mac.

```yaml
name: Release

# Publishes to PyPI when a version tag is pushed. PyPI trusts this workflow (trusted publishing),
# so there is no token to store: the publisher there names this file and the `pypi` environment.
on:
  push:
    tags: ["v*"]

permissions:
  contents: read

jobs:
  test:
    name: tests
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
        with:
          python-version: "3.12"
      - name: Tag matches the package version
        run: test "$GITHUB_REF_NAME" = "v$(uv version --short)"
      - run: uv run --locked pytest

  publish:
    name: publish to PyPI
    needs: test
    runs-on: ubuntu-latest
    timeout-minutes: 10
    environment: pypi
    permissions:
      contents: read
      id-token: write # only this job can ask PyPI for an upload token
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
      - run: uv build
      - run: uv publish --trusted-publishing always
```
