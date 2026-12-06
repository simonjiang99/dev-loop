# dev-loop

Minimal deterministic multi-agent dev-loop engine v5 (`scripts/loop.py`, `scripts/devloop/{state,policy,review,quota,store,verify,runner}.py`).
- Gates (`.devloop/manifest.json`): `/usr/bin/python3 -m compileall -f -q scripts`, `/usr/bin/python3 scripts/lint_repo.py`, `python3 -m unittest discover -s scripts -q`.
- Global skill symlinks point live to `main`; develop in a separate branch/worktree.
