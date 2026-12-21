---
worth: yes
where: src/lbx/letterboxd/session.py:64
added: 2026-12-20
---
# confirm real lbx commands write the shared pacer state

The cross-process pacer keeps its state in `<cache_dir>/pacing.json` (`config.cache_dir()`, which
resolves to `~/.local/cache/lbx` on this machine). After a passing read-only live run on 2026-12-20,
that file did not exist. The likely reason is that the live tests use a temporary cache folder, but that
was not checked.

Run two or three real `lbx` commands, then confirm `pacing.json` and `pacing.lock` exist with mode 0600
and that the token and timestamp values change between commands. If the file never appears, the pacing
across processes is not working and this becomes a bug. Blocks 1.0.
