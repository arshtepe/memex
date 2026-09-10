#!/usr/bin/env python3
"""PreToolUse guard: stop a Claude session from editing, or switching the branch of, a folder another
session is working in.

It asks the server, which keeps the lock table. Edits lease the edited file's directory; git commands that
move HEAD or rewrite the tree need the whole checkout. Allowed work is leased for this session as a side
effect, so a session that simply works in a folder is protected without ever calling path_lock.

Exit 2 with a message on stderr blocks the tool call and hands the message to the model. Anything that
goes wrong here (server down, a parse this does not understand) allows the call: a guard that can wedge a
session is worse than none.

Detection is deliberately conservative. It sees Edit/Write/NotebookEdit, git subcommands, and the common
shell ways of writing a file (sed -i, redirection, tee, mv, cp, rm). A script that writes files on its own
(python -c, a build) is not seen.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re
import shlex
import subprocess
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pathkey  # noqa: E402  (shared with the server: one idea of what a path is)
from hooklog import Run  # noqa: E402

_DEFAULT_SKIP = ["/dev/", "/tmp/", "/private/tmp/", "/private/var/", "/var/folders/", "C:/Windows/"]
for _v in ("TEMP", "TMP", "TMPDIR"):                       # the OS temp dir, whatever it is called here
    if os.environ.get(_v):
        _DEFAULT_SKIP.append(pathkey.canon(os.environ[_v]).rstrip("/") + "/")
SKIP_PREFIXES = tuple(pathkey.key(p) for p in os.environ.get("LESSONS_GUARD_SKIP", ",".join(_DEFAULT_SKIP)).split(",") if p)
WHOLE_CHECKOUT = {"checkout", "switch", "reset", "rebase", "pull", "merge", "stash", "cherry-pick",
                  "revert", "am", "clean"}
SHELL_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_git_cache: dict[str, tuple[str, str, str]] = {}


def repo_of(path: str) -> tuple[str, str, str]:
    """(root, remote, branch) for the git checkout containing path, or ('', '', '') outside one."""
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    if not d:
        return "", "", ""
    if d in _git_cache:
        return _git_cache[d]

    def g(*a: str) -> str:
        try:
            return subprocess.run(["git", "-C", d, *a], capture_output=True, text=True, timeout=1).stdout.strip()
        except Exception:
            return ""
    root = g("rev-parse", "--show-toplevel")
    out = (root, g("config", "--get", "remote.origin.url"), g("rev-parse", "--abbrev-ref", "HEAD")) if root else ("", "", "")
    _git_cache[d] = out
    return out


def resolve(p: str, cwd: str) -> str:
    # pathkey.join expands variables and understands C:\x, C:/x, Git Bash /c/x and UNC. Expansion matters:
    # shlex leaves "$HOME/..." alone, and an unexpanded one resolved against the cwd, walked up to whatever
    # repo the terminal was in, and leased the wrong checkout (2026-09-10).
    return pathkey.join(cwd, p)


def skipped(path: str) -> bool:
    k = pathkey.key(path)
    return not path or k in ("/",) or bool(re.match(r"^[a-z]:/?$", k)) or k.startswith(SKIP_PREFIXES)


def bash_targets(cmd: str, cwd: str) -> list[tuple[str, bool, str]]:
    """[(path, whole_checkout, why)] for the parts of a shell command that change files."""
    out = []
    for seg in SHELL_SPLIT.split(cmd):
        seg = seg.strip()
        if not seg:
            continue
        try:
            tok = shlex.split(seg, posix=True)
        except ValueError:
            tok = seg.split()
        if not tok:
            continue
        if tok[0] == "cd" and len(tok) > 1:
            cwd = resolve(tok[1], cwd)
            if "$" in cwd or "`" in cwd:        # still unexpanded (e.g. $(...)): do not guess where we are
                return []
            continue
        if tok[0] == "git":
            gdir, i = cwd, 1
            while i < len(tok) and tok[i].startswith("-"):
                if tok[i] == "-C" and i + 1 < len(tok):
                    gdir = resolve(tok[i + 1], cwd)
                    i += 2
                    continue
                i += 1
            sub = tok[i] if i < len(tok) else ""
            rest = tok[i + 1:]
            if sub in WHOLE_CHECKOUT:
                if sub in ("checkout", "restore") and "--" in rest:        # path-level: git checkout -- <files>
                    out += [(resolve(p, gdir), False, f"git {sub} -- path") for p in rest[rest.index("--") + 1:]]
                else:
                    out.append((gdir, True, f"git {sub}"))
            elif sub == "add" and any(a in ("-A", "--all", ".") for a in rest):
                out.append((gdir, True, "git add -A"))
            elif sub == "commit" and any(a in ("-a", "--all") or (a.startswith("-") and not a.startswith("--") and "a" in a[1:]) for a in rest):
                out.append((gdir, True, "git commit -a"))
            elif sub == "add":
                out += [(resolve(p, gdir), False, "git add") for p in rest if not p.startswith("-")]
            continue
        if tok[0] in ("sed", "perl") and any(t == "-i" or t.startswith("-i") for t in tok[1:]):
            files = [t for t in tok[1:] if not t.startswith("-") and not re.match(r"^s[/|#]|^\d|^'|^/.*/", t)]
            if files:
                out.append((resolve(files[-1], cwd), False, f"{tok[0]} -i"))
        if tok[0] in ("mv", "cp", "rm", "touch", "mkdir") and len(tok) > 1:
            args = [t for t in tok[1:] if not t.startswith("-")]
            for a in (args if tok[0] in ("rm", "touch", "mkdir") else args[-1:]):
                out.append((resolve(a, cwd), False, tok[0]))
        if tok[0] == "tee":
            out += [(resolve(t, cwd), False, "tee") for t in tok[1:] if not t.startswith("-")]
        for m in re.finditer(r"(?<![0-9&])>>?\s*([^\s|;&<>]+)", seg):        # > file, >> file (not 2>&1)
            out.append((resolve(m.group(1), cwd), False, "redirect"))
    return out


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    run = Run("path_guard", payload)
    tool, inp = payload.get("tool_name") or "", payload.get("tool_input") or {}
    cwd = pathkey.canon(payload.get("cwd") or os.getcwd())
    raw: list[tuple[str, bool, str]] = []
    if tool in ("Edit", "Write", "MultiEdit"):
        raw = [(resolve(inp.get("file_path") or "", cwd), False, tool)]
    elif tool == "NotebookEdit":
        raw = [(resolve(inp.get("notebook_path") or "", cwd), False, tool)]
    elif tool == "Bash":
        raw = bash_targets(inp.get("command") or "", cwd)
    raw = [t for t in raw if not skipped(t[0])]
    if not raw:
        run.done(decision="skipped_readonly", tool=tool)
        return 0
    targets, seen = [], set()
    for path, whole, why in raw:
        root, remote, branch = repo_of(path)
        if not root:
            continue
        root = pathkey.canon(root)
        lease = root if whole else pathkey.canon(path if os.path.isdir(path) else os.path.dirname(path))
        key = (lease, whole)
        if key in seen:
            continue
        seen.add(key)
        targets.append({"path": lease, "whole_checkout": whole, "root": root, "remote": remote,
                         "branch": branch, "why": why})
    if not targets:
        run.done(decision="skipped_outside_git", tool=tool)
        return 0
    try:
        req = urllib.request.Request("http://127.0.0.1:8765/lock/check",
                                     data=json.dumps({"session_id": payload.get("session_id") or "",
                                                      "tool": tool, "targets": targets}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=2.5) as r:
            res = json.loads(r.read().decode())
    except Exception as e:
        run.done(decision="allowed_server_error", tool=tool, error=f"{type(e).__name__}: {e}"[:200])
        return 0
    run.set(tool=tool, targets=[f"{'ROOT ' if t['whole_checkout'] else ''}{t['path']} ({t['why']})" for t in targets])
    if res.get("allowed", True):
        run.done(decision="allowed")
        return 0
    run.done(decision="denied")
    print(res.get("message") or "BLOCKED: another Claude session is working in this path.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
