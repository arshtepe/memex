#!/usr/bin/env python3
"""Keep one memory per installed skill, so memory selection can suggest a skill for a prompt or a moment and the path
guard can require it (server.py do_skill_sync has the rules).

    python3 tools/sync_skills.py            # show what would change
    python3 tools/sync_skills.py --apply    # record, adopt, refresh, retire

Skills are read on this machine, which the server in Docker cannot see:
  - every Claude config dir: ~/.claude and ~/.claude-* (a second account), skills/<name>/SKILL.md, scope global
  - repositories: <repo>/.claude/skills/<name>/SKILL.md under the roots below, scoped to that repo (scopes.py)
Plugin skills are left out: they come and go with plugins and are listed by Claude Code itself.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hooks"))
import server_auth  # noqa: E402

REPO_ROOTS = [p for p in os.environ.get("LESSONS_SKILL_REPO_ROOTS", os.path.expanduser("~/Projects")).split(",") if p]
SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".venv", "venv", "Pods", "DerivedData", ".next"}


def frontmatter(path: str) -> dict:
    """name and description from a SKILL.md YAML header: plain, quoted, or a folded/literal block (> or |)."""
    try:
        text = open(path, errors="ignore").read()
    except OSError:
        return {}
    m = re.match(r"---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    out, key, block = {}, None, []
    for line in m.group(1).splitlines():
        head = re.match(r"([A-Za-z_-]+):\s*(.*)$", line)
        if head and not line.startswith((" ", "\t")):
            if key and block:
                out[key] = " ".join(block)
            key, val, block = head.group(1), head.group(2).strip(), []
            if val in (">", "|", ">-", "|-"):
                continue
            out[key], key = val.strip("'\""), None
        elif key:
            block.append(line.strip())
    if key and block:
        out[key] = " ".join(block)
    return out


def repo_skill_files() -> list[str]:
    found = []
    for root in REPO_ROOTS:
        for dirpath, dirnames, _ in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and (d == ".claude" or not d.startswith("."))]
            if dirpath.count(os.sep) - root.count(os.sep) > 6:
                dirnames[:] = []
                continue
            if os.path.basename(dirpath) == ".claude" and os.path.isdir(os.path.join(dirpath, "skills")):
                found += glob.glob(os.path.join(dirpath, "skills", "*", "SKILL.md"))
                dirnames[:] = []
    return found


def discover() -> list[dict]:
    from scopes import repo_for
    skills, seen = [], set()
    user = sorted(glob.glob(os.path.expanduser("~/.claude/skills/*/SKILL.md"))) + \
        sorted(glob.glob(os.path.expanduser("~/.claude-*/skills/*/SKILL.md")))
    for path in user + sorted(repo_skill_files()):
        fm = frontmatter(path)
        name = (fm.get("name") or os.path.basename(os.path.dirname(path))).strip().lower()
        scope = "global" if path in user else (repo_for(path) or "global")
        if not fm.get("description") or (name, scope) in seen:
            continue
        seen.add((name, scope))
        skills.append({"name": name, "description": fm["description"], "source": path, "scope": scope})
    return skills


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--list", action="store_true", help="only print the skills found")
    a = ap.parse_args()
    skills = discover()
    if a.list:
        for sk in skills:
            print(f"{sk['name']:28s} {sk['scope']:18s} {sk['source']}")
        return 0
    req = urllib.request.Request(server_auth.SERVER + "/skills/sync", data=json.dumps({"skills": skills, "apply": a.apply}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    plan = json.loads(urllib.request.urlopen(req, timeout=120).read().decode())
    print(f"{len(skills)} skills found; " + ("applied" if a.apply else "dry run (--apply to write)"))
    for k in ("record", "adopt", "refresh", "retire", "unchanged"):
        for row in plan.get(k, []):
            print(f"  {k:9s} {row.get('skill'):28s} {row.get('id') or row.get('scope') or ''} {row.get('note') or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
