---
worth: yes
where: scripts/homebrew_formula.py
added: 2026-12-23
---
# publish lbxd to Homebrew

People should install `lbxd` with `brew install alewkinr/tap/lbxd`, from the same tag that publishes to PyPI.
The formula generator is done, and its formula builds and works with Homebrew on Linux. macOS is not tried yet.

1. Create the public repository `alewkinr/homebrew-tap` with at least a README.
2. Add a deploy key with write access to the tap, and store its private half as the secret `HOMEBREW_TAP_KEY`
   of `alewkinr/lbxd`.
3. Replace `.github/workflows/release.yml` with the workflow below. A cloud session cannot push workflow files.
4. Run it by hand ("Run workflow"). This builds and tests the formula on macOS, checks
   the key and publishes nothing.
5. Release 0.1.0 (see `tag-0.1.0`), then remove this item.

```yaml
name: Release

# A version tag releases to PyPI and Homebrew. Both get the same source archive, and nothing is
# published before the Homebrew formula was built and tested on a Mac and the key of the tap was
# checked. A manual run ("Run workflow") only tests.
on:
  push:
    tags: ["v*"]
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: release

jobs:
  build:
    name: test and build
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
        with:
          python-version: "3.12"
      - name: Tag matches the package version
        if: github.ref_type == 'tag'
        run: test "$GITHUB_REF_NAME" = "v$(uv version --short)"
      - run: uv run --locked pytest
      - run: uv build
      - name: Write the Homebrew formula
        run: uv run --locked python scripts/homebrew_formula.py dist/*.tar.gz > lbxd.rb
      - uses: actions/upload-artifact@v7
        with:
          name: release
          path: |
            dist/
            lbxd.rb

  tap-key:
    name: check the key of the Homebrew tap
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v7
        with:
          repository: alewkinr/homebrew-tap
          ssh-key: ${{ secrets.HOMEBREW_TAP_KEY }} # a deploy key that can write to the tap only
      - name: The key can push
        run: git push --dry-run origin HEAD

  homebrew-test:
    name: build the formula on macOS
    needs: build
    runs-on: macos-latest
    timeout-minutes: 45
    env:
      HOMEBREW_NO_ANALYTICS: 1
      HOMEBREW_NO_INSTALL_CLEANUP: 1
    steps:
      - uses: actions/download-artifact@v8
        with:
          name: release
      - name: Install and test it from the archive that is not on PyPI yet
        run: |
          brew update
          brew tap-new --no-git local/release
          formula="$(brew --repository local/release)/Formula/lbxd.rb"
          mkdir -p "$(dirname "$formula")"
          archive="$(ls "$PWD"/dist/*.tar.gz)"
          # only the first url is the one of lbxd
          awk -v url="file://$archive" '!done && /^  url / { $0 = "  url \"" url "\""; done = 1 } 1' \
            lbxd.rb > "$formula"
          brew install --build-from-source --verbose local/release/lbxd
          brew test --verbose local/release/lbxd

  pypi:
    name: publish to PyPI
    if: github.ref_type == 'tag'
    needs: [homebrew-test, tap-key]
    runs-on: ubuntu-latest
    timeout-minutes: 10
    environment: pypi
    permissions:
      id-token: write # only this job can ask PyPI for an upload token
    steps:
      - uses: actions/download-artifact@v8
        with:
          name: release
      - uses: astral-sh/setup-uv@v10.4.2
      - run: uv publish --trusted-publishing always

  homebrew:
    name: publish to Homebrew
    if: github.ref_type == 'tag'
    needs: pypi
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/download-artifact@v8
        with:
          name: release
      - uses: actions/checkout@v7
        with:
          repository: alewkinr/homebrew-tap
          ssh-key: ${{ secrets.HOMEBREW_TAP_KEY }}
          path: tap
      - name: Push the formula
        run: |
          mkdir -p tap/Formula
          cp lbxd.rb tap/Formula/lbxd.rb
          cd tap
          git add Formula/lbxd.rb
          if git diff --cached --quiet; then exit 0; fi
          git -c user.name="github-actions[bot]" \
            -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
            commit -m "lbxd ${GITHUB_REF_NAME#v}"
          git push
```
