#!/usr/bin/env python3
"""Install ~/.claude/agents/memory-picker.md with the memory index inside it, so picker spawns share the prompt cache.

The agent file is the subagent's system prompt, which comes before the SITUATION the session writes, so its bytes are
a prefix every spawn can read from the cache instead of writing again (the index Read after the SITUATION was ~40k
fresh tokens a spawn, finding 8d3d0bda). The server keeps the snapshot and a delta per snapshot version in
logs/picker/ (server.picker_snapshot); this only turns the current snapshot into the agent file. A session keeps the
agent file it started with, so installing a new one never disturbs a running session: it reads its own delta.

Without a snapshot it installs the plain agent (agents/memory-picker.md), which reads the whole index as before.

usage: picker_agent.py [--check]      # --check: print what is installed, change nothing
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TEMPLATE = os.path.join(ROOT, "agents", "memory-picker.md")
PICKER_DIR = os.path.join(ROOT, "logs", "picker")
# tests/run.sh points this elsewhere: hooks run in the tests must never rewrite the live agent file.
TARGET = os.environ.get("LESSONS_PICKER_AGENT") or os.path.join(os.path.expanduser("~"), ".claude", "agents",
                                                              "memory-picker.md")

READ_STEP = ("1. Read the INDEX file once, all of it, with the Read tool. Each line is one memory:\n"
             "   `id [kind/scope] WHEN: situation | rule`. Its second line states how many memories it holds.")
COUNT_STEP = "   - `INDEX: <N> memories` with the number from the file's second line (this proves the file was read),"


def build(template: str, ver: str, snapshot: str, delta_path: str) -> str:
    """The agent text for snapshot `ver`. Raises ValueError if the template no longer has the steps it rewrites."""
    if READ_STEP not in template or COUNT_STEP not in template:
        raise ValueError("agents/memory-picker.md no longer has the steps picker_agent.py rewrites")
    lines = [l for l in snapshot.splitlines() if l and not l.startswith("#")]
    step = (f"1. Your INDEX is the snapshot at the end of these instructions ({len(lines)} memories, snapshot {ver}). "
            "Each line is one memory:\n"
            "   `id [kind/scope] WHEN: situation | rule`. Before picking, Read ONE small file with the Read tool:\n"
            f"   `{delta_path}`. It lists the memories added or changed since the snapshot (pick from those too)\n"
            "   and the ids no longer active (never pick those); its first line says how many memories there are now.\n"
            "   Do not Read the INDEX file named in your prompt. Only if that small file does not exist, Read the INDEX\n"
            "   file instead, all of it, and use it in place of the snapshot.")
    count = ("   - `INDEX: <N> memories` with the number from the first line of the file you read (this proves it was "
             "read),")
    body = template.replace(READ_STEP, step).replace(COUNT_STEP, count).rstrip()
    return body + f"\n\n# INDEX snapshot {ver}\n\n" + "\n".join(lines) + "\n"


def wanted() -> tuple[str, str]:
    """(text to install, what it is). Falls back to the plain template if there is no usable snapshot."""
    template = open(TEMPLATE, encoding="utf-8").read()
    try:
        with open(os.path.join(PICKER_DIR, "current.json"), encoding="utf-8") as fh:
            ver = json.load(fh)["ver"]
        with open(os.path.join(PICKER_DIR, f"snap-{ver}.md"), encoding="utf-8") as fh:
            snapshot = fh.read()
        return build(template, ver, snapshot, os.path.join(PICKER_DIR, f"delta-{ver}.md")), f"snapshot {ver}"
    except (OSError, ValueError, KeyError):
        return template, "plain (no snapshot yet)"


def install() -> str:
    """Write the agent file if it differs; returns what is installed. Never raises."""
    try:
        text, what = wanted()
        try:
            with open(TARGET, encoding="utf-8", newline="") as fh:
                if fh.read() == text:
                    return what
        except OSError:
            pass
        os.makedirs(os.path.dirname(TARGET), exist_ok=True)
        tmp = TARGET + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, TARGET)
        return what + " (installed)"
    except Exception as e:  # noqa: BLE001  a session start must never fail over this
        return f"error: {type(e).__name__}: {e}"[:200]


if __name__ == "__main__":
    if "--check" in sys.argv:
        text, what = wanted()
        try:
            same = open(TARGET, encoding="utf-8", newline="").read() == text
        except OSError:
            same = False
        print(f"{what}: {'installed' if same else 'NOT installed'} at {TARGET}")
    else:
        print(install())
