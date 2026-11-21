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

import glob
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TEMPLATE = os.path.join(ROOT, "agents", "memory-picker.md")
# The same picker without the snapshot: it Reads the INDEX file its prompt names. Domain sessions (Truth Systems) use it,
# because the snapshot is the shared index. Before 2026-11-21 those sessions were told to spawn general-purpose instead,
# and general-purpose pickers ran commands or edited files in 204 of 976 runs (finding be3eba90); this type has only
# Read and lessons_get.
INDEX_TEMPLATE = os.path.join(ROOT, "agents", "memory-picker-index.md")
PICKER_DIR = os.path.join(ROOT, "logs", "picker")


def targets() -> list:
    """The agent file in every Claude Code config dir these hooks run from. A config dir has its own agents/, so a dir
    without the file gets no memory-picker type: on 2026-09-28 the Mac CLI (`claude` alias, ~/.claude-speechify) always
    fell back to a general-purpose agent and fetched about a third as many memories per prompt as the desktop app.
    ~/.claude, the running session's CLAUDE_CONFIG_DIR, and any other ~/.claude-* dir whose settings.json runs these
    hooks. tests/run.sh sets LESSONS_PICKER_AGENT so hooks run in the tests never rewrite a live agent file."""
    if os.environ.get("LESSONS_PICKER_AGENT"):
        return [os.environ["LESSONS_PICKER_AGENT"]]
    home = os.path.expanduser("~")
    dirs = [os.path.join(home, ".claude")]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        dirs.append(os.environ["CLAUDE_CONFIG_DIR"])
    for d in sorted(glob.glob(os.path.join(home, ".claude-*"))):
        try:
            with open(os.path.join(d, "settings.json"), encoding="utf-8") as fh:
                text = fh.read()
                if "memex/hooks" in text or "lessons-mem0" in text:
                    dirs.append(d)
        except OSError:
            pass
    out, seen = [], set()
    for d in dirs:
        real = os.path.realpath(d)
        if os.path.isdir(d) and real not in seen:
            seen.add(real)
            out.append(os.path.join(d, "agents", "memory-picker.md"))
    return out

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


def files() -> list[tuple[str, str]]:
    """(target path, text) for both picker types in every config dir: the snapshot one and the index-reading one."""
    text, _ = wanted()
    out = [(t, text) for t in targets()]
    with open(INDEX_TEMPLATE, encoding="utf-8") as fh:
        plain = fh.read()
    out += [(os.path.join(os.path.dirname(t), "memory-picker-index.md"), plain) for t in targets()]
    return out


def install() -> str:
    """Write both agent files into every target that differs; returns what is installed where. Never raises."""
    try:
        _, what = wanted()
        todo = files()
    except Exception as e:  # noqa: BLE001  a session start must never fail over this
        return f"error: {type(e).__name__}: {e}"[:200]
    done = []
    for target, text in todo:
        try:
            try:
                with open(target, encoding="utf-8", newline="") as fh:
                    if fh.read() == text:
                        continue
            except OSError:
                pass
            os.makedirs(os.path.dirname(target), exist_ok=True)
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            os.replace(tmp, target)
            done.append(target)
        except Exception as e:  # noqa: BLE001
            done.append(f"{target}: error {type(e).__name__}")
    return what + (f" (installed: {', '.join(done)})" if done else "")


if __name__ == "__main__":
    if "--check" in sys.argv:
        _, what = wanted()
        for target, text in files():
            try:
                same = open(target, encoding="utf-8", newline="").read() == text
            except OSError:
                same = False
            print(f"{what}: {'installed' if same else 'NOT installed'} at {target}")
    else:
        print(install())
