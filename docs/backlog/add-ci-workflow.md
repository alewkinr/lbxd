---
worth: yes
added: 2026-12-20
---
# add a CI workflow for tests and lint

The repo has no `.github/` folder, so PR #1 merged with no checks. `pyproject.toml` promises Python
`>=3.12`, but the tests have only run on 3.14 locally.

Add a GitHub Actions job that runs `uv sync`, `uv run pytest`, `uv run ruff check` and
`uv run ruff format --check` on 3.12 and the latest Python. Live tests stay out of CI: they need
credentials, and Cloudflare blocks datacenter IPs.
