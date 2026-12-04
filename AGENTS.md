# dev-loop

Deterministic multi-agent dev-loop engine (`scripts/loop.py`, `scripts/devloop/`).
- Gates (`.devloop/manifest.json`): `/usr/bin/python3 -m compileall -f -q scripts`, `/usr/bin/python3 scripts/lint_repo.py`, `python3 -m unittest discover -s scripts -q`.
- Global skill symlinks point live to `main`; develop in a separate branch/worktree.
