---
worth: yes
added: 2026-12-23
---
# publish lbxd to Homebrew

People should install `lbxd` with `brew install alewkinr/tap/lbxd`. Do it after 0.1.0 is on PyPI (see
`tag-0.1.0`), because the formula installs that release.

1. Create the public repository `alewkinr/homebrew-tap`.
2. Add a formula that installs the PyPI release. The risk is `curl_cffi`, which has compiled code: the `yt-dlp`
   formula of Homebrew shows how to build it against `curl-impersonate`. Test the formula on a Mac.
3. Add the command to the README.

Also open: whether the GitHub repository goes public. The PyPI package contains the source code either way.
