---
worth: later
added: 2026-12-20
---
# decide how lbx is installed

Today `lbx` runs from a checkout with `uv run`. An agent on another machine needs a one-line install.
The options are `uv tool install git+https://github.com/alewkinr/lbx` (works while the repo is private
only with GitHub auth) or publishing to PyPI.

The PyPI name `lbx` is taken by an unrelated project (checked 2026-12-23), so PyPI needs another
distribution name; the command can stay `lbx`. That project also installs under the name `lbx`, so
`uv tool install lbx` gets the wrong program.

Unknown that settles it: whether the repo goes public. If only your own machines use it, the git install is enough and this can drop to a README note.
