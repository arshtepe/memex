#!/usr/bin/env python3
"""tools/workspace.py against a throwaway local repo and a temp config; touches nothing real.

    LESSONS_SERVER=http://127.0.0.1:18765 python3 tests/integration/workspace_scenarios.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # repo root
WS = os.path.join(HERE, "tools", "workspace.py")


def sh(*a, cwd=None):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True)


def end(s):
    urllib.request.urlopen(urllib.request.Request(os.environ.get("LESSONS_SERVER", "http://127.0.0.1:18765") + "/session/end", data=json.dumps({"session_id": s}).encode(),
                                                  headers={"Content-Type": "application/json"}), timeout=10)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="ws-test-")
    origin, seed = os.path.join(tmp, "origin.git"), os.path.join(tmp, "seed")
    sh("git", "init", "-q", "--bare", "-b", "main", origin)
    sh("git", "clone", "-q", origin, seed)
    open(os.path.join(seed, "README"), "w").write("x\n")
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "init", cwd=seed) if False else None
    sh("git", "add", "README", cwd=seed)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", cwd=seed)
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    cfg = os.path.join(tmp, "space", "config.json")
    os.makedirs(os.path.dirname(cfg))
    json.dump({"base": os.path.dirname(cfg), "repos": {"demo": {"remote": origin, "default_branch": "main", "pool": [],
                                                               "max_clones": 2, "clone_args": [], "setup": []}}}, open(cfg, "w"))
    sess = ["WSTEST-AAAA", "WSTEST-BBBB", "WSTEST-CCCC", "WSTEST-DDDD"]
    for s in sess:
        end(s)

    def acquire(s, branch):
        r = sh(sys.executable, WS, "--config", cfg, "acquire", "--repo", "demo", "--branch", branch, "--session", s, "--purpose", f"test {branch}")
        out = json.loads(r.stdout) if r.stdout.strip() else None
        return r.returncode, out, r.stderr

    d1, d2 = os.path.join(tmp, "space", "demo", "1"), os.path.join(tmp, "space", "demo", "2")
    bad = 0

    def expect(label, cond, detail=""):
        nonlocal bad
        bad += not cond
        print(f"{'ok ' if cond else 'BAD'} {label}" + (f"   [{detail}]" if not cond and detail else ""))

    rc, out, err = acquire("WSTEST-AAAA", "feat/a")
    expect("A: empty space -> clones demo/1 on feat/a (new branch from origin/main)",
           rc == 0 and out and out["path"] == d1 and out["branch"] == "feat/a" and not out["reused"], err[-200:])
    rc, out, err = acquire("WSTEST-BBBB", "feat/b")
    expect("B: demo/1 is A's -> clones demo/2", rc == 0 and out and out["path"] == d2 and out["branch"] == "feat/b", err[-200:])
    rc, out, err = acquire("WSTEST-CCCC", "feat/c")
    expect("C: both taken, max_clones 2 -> refused, says who holds what", rc == 2 and "No free checkout" in err, err[-200:])
    sh(sys.executable, WS, "--config", cfg, "release", "--session", "WSTEST-AAAA")
    rc, out, err = acquire("WSTEST-CCCC", "feat/c")
    expect("C after A released: reuses demo/1, switched to feat/c", rc == 0 and out and out["path"] == d1 and out["branch"] == "feat/c" and out["reused"], err[-200:])
    open(os.path.join(d2, "README"), "a").write("unfinished\n")      # B leaves uncommitted work
    sh(sys.executable, WS, "--config", cfg, "release", "--session", "WSTEST-BBBB")
    rc, out, err = acquire("WSTEST-DDDD", "feat/d")
    expect("D: demo/2 free but has uncommitted work -> skipped, not reused", rc == 2 and "uncommitted" in err, err[-300:])
    lst = sh(sys.executable, WS, "--config", cfg, "list").stdout
    expect("list shows both clones with their state", "demo/1" in lst and "demo/2" in lst and "uncommitted" in lst, lst)

    for s in sess:
        end(s)
    shutil.rmtree(tmp, ignore_errors=True)
    print("ALL OK" if not bad else f"{bad} FAILURES")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
