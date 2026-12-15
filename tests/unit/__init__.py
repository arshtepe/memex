"""Refuse to run inside a git hook's environment (see tests/run.sh): `git init` in a test would turn the real repo bare."""
import os

_leaked = [k for k in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR") if os.environ.get(k)]
if _leaked:
    raise RuntimeError(f"{', '.join(_leaked)} set: run the tests through tests/run.sh, which clears git's hook variables. "
                       "Inherited, they make `git init <tmp>` re-initialise the real repository as bare.")
