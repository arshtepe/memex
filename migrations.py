"""One-time changes to stored memories that a code change needs, run by the server at start, each once per store.

Each migration rewrites memories in place through the server's patch(): the id, confidence and history stay, the
change syncs to paired servers like any edit, and running it again changes nothing (so every machine may run it).
Done ones are listed in DONE_FILE.

tool paths (2026-12-15): session coordination, shared resources, the jobs board and the tools that came with them
(prwatch, workspace, resource, jobs, session_copy) moved out of memex into loom (a separate repo, ~/.loom), which was
briefly called the orchestrator and lived in ~/.memex/orchestrator. Active memories that tell a session to run one of
those tools get the ~/.loom path. Two names, one rewrite: a store that ran the first one runs the second for the
memories that got the interim path.
"""
from __future__ import annotations

import json
import os
import re
import time

DONE_FILE = os.environ.get("LESSONS_MIGRATIONS_FILE", "/data/migrations.json")
TEXT_FIELDS = ("trigger", "rule", "evidence", "breaks_when", "verify", "wrong_prior")
TOOLS = r"(prwatch|workspace|resource|jobs|session_copy)\.py"
PATHS = [
    # ~/.memex/memex/tools/x.py, $HOME/.memex/memex/tools/x.py, %USERPROFILE%\.memex\memex\tools\x.py
    (re.compile(r"\.memex([/\\])memex[/\\]tools[/\\]" + TOOLS), r".loom\1tools\1\2.py"),
    # the interim home: ~/.memex/orchestrator/... (its orch/ package is loom/ now)
    (re.compile(r"\.memex([/\\])orchestrator[/\\]orch[/\\]"), r".loom\1loom\1"),
    (re.compile(r"\.memex([/\\])orchestrator([/\\])"), r".loom\2"),
    # a bare tools/x.py: in a memex memory that meant the memex checkout
    (re.compile(r"(?<![\w/\\.-])tools/" + TOOLS), r"~/.loom/tools/\1.py"),
    (re.compile(r"(?<![\w/\\.-])hooks/jobs\.py"), "~/.loom/loom/jobs.py"),
    (re.compile(r"(?<![\w/\\.-])resources\.json"), "~/.loom/config/resources.json"),
]


def rewrite_paths(text: str) -> str:
    for rx, repl in PATHS:
        text = rx.sub(repl, text)
    return text


def tool_paths(all_lessons, patch) -> int:
    changed = 0
    for l in all_lessons(None, "active", None):
        new = {f: rewrite_paths(l[f]) for f in TEXT_FIELDS if isinstance(l.get(f), str) and l[f]}
        new = {f: v for f, v in new.items() if v != l[f]}
        if new:
            patch(l["id"], **new)
            changed += 1
    return changed


MIGRATIONS = [("tool-paths-orchestrator", tool_paths), ("tool-paths-loom", tool_paths)]


def run(all_lessons, patch, log=print) -> dict:
    try:
        with open(DONE_FILE) as fh:
            done = json.load(fh)
    except (OSError, ValueError):
        done = {}
    out = {}
    for name, fn in MIGRATIONS:
        if name in done:
            continue
        try:
            n = fn(all_lessons, patch)
        except Exception as e:  # noqa: BLE001  a failed migration is retried at the next start, never blocks serving
            log(f"migration {name} failed: {type(e).__name__}: {e}")
            continue
        done[name] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "changed": n}
        out[name] = n
        log(f"migration {name}: {n} memories changed")
        try:
            with open(DONE_FILE + ".tmp", "w") as fh:
                json.dump(done, fh)
            os.replace(DONE_FILE + ".tmp", DONE_FILE)
        except OSError:
            pass
    return out
