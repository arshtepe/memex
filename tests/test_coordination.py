#!/usr/bin/env python3
"""Coordination rules between sessions, against the live server. Uses its own fake sessions and paths; cleans up
after itself. Run after any change to locks.py, path_guard.py or policy.json:

    python3 tests/test_coordination.py
"""
from __future__ import annotations

import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8765"
COOP = "git@example.com:test/coop-repo.git"            # no policy entry -> cooperative
PLAT = "git@github.com:SpeechifyInc/platform.git"      # policy.json -> per_branch
SESS = ["TSTCOOP-A1", "TSTCOOP-B2", "TSTCOOP-C3", "TSTPLAT-P1", "TSTPLAT-P2", "TSTPLAT-P3", "TSTDRFT-D1",
        "TSTEXCL-E1", "TSTEXCL-E2", "TSTWIN0-W1", "TSTWIN0-W2"]


def post(path, body):
    r = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(r, timeout=15))


def mcp(tool, args):
    H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    def rpc(b, sid=None):
        h = dict(H)
        if sid:
            h["mcp-session-id"] = sid
        with urllib.request.urlopen(urllib.request.Request(BASE + "/mcp", data=json.dumps(b).encode(), headers=h), timeout=30) as r:
            sid = r.headers.get("mcp-session-id") or sid
            raw = r.read().decode()
        d = [json.loads(l[5:]) for l in raw.splitlines() if l.startswith("data:")]
        return sid, (d[-1] if d else {})
    sid, _ = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    _, r = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}, sid)
    return " ".join(c.get("text", "") for c in r.get("result", {}).get("content", []))


def chk(sess, path, op, root, remote, branch="feature"):
    r = post("/lock/check", {"session_id": sess, "tool": "test", "targets": [
        {"path": path, "op": op, "root": root, "remote": remote, "branch": branch, "why": op}]})
    kind = r["message"].split(":")[0].split(" ")[0] if r["message"] else ""
    return r["allowed"], kind


def main() -> int:
    for s in SESS:
        post("/session/end", {"session_id": s})
    C, P, D, E, W = "/t/coop", "/t/platform", "/t/drift", "/t/excl", "C:/Users/T/coop"
    cases = [
        # cooperative repo: FE and BE side by side
        ("A1 edits web/a.ts",                        lambda: chk("TSTCOOP-A1", f"{C}/web/a.ts", "edit", C, COOP), True),
        ("B2 edits services/b.ts (FE + BE)",         lambda: chk("TSTCOOP-B2", f"{C}/services/b.ts", "edit", C, COOP), True),
        ("B2 edits web/other.ts (same dir)",         lambda: chk("TSTCOOP-B2", f"{C}/web/other.ts", "edit", C, COOP), True),
        ("B2 edits web/a.ts (same FILE)",            lambda: chk("TSTCOOP-B2", f"{C}/web/a.ts", "edit", C, COOP), False),
        ("B2 git checkout (A1 working)",             lambda: chk("TSTCOOP-B2", C, "branch", C, COOP), False),
        ("A1 git add -A (B2 working)",               lambda: chk("TSTCOOP-A1", C, "stage_all", C, COOP), False),
        ("A1 git add web/a.ts (explicit path)",      lambda: chk("TSTCOOP-A1", f"{C}/web/a.ts", "index", C, COOP), True),
        ("A1 own file again",                        lambda: chk("TSTCOOP-A1", f"{C}/web/a.ts", "edit", C, COOP), True),
        ("-- B2 ends its session",                   lambda: (post("/session/end", {"session_id": "TSTCOOP-B2"}) and None) or (True, ""), True),
        ("A1 git checkout (alone now)",              lambda: chk("TSTCOOP-A1", C, "branch", C, COOP), True),
        ("C3 edits during A1's switch",              lambda: chk("TSTCOOP-C3", f"{C}/web/z.ts", "edit", C, COOP), False),
        # platform: per branch
        ("P1 edits services/llm/a.ts on feat/x",     lambda: chk("TSTPLAT-P1", f"{P}/services/llm/a.ts", "edit", P, PLAT, "feat/x"), True),
        ("P2 edits services/web/b.ts, not joined",   lambda: chk("TSTPLAT-P2", f"{P}/services/web/b.ts", "edit", P, PLAT, "feat/x"), False),
        ("P2 joins with a shared path_lock",         lambda: ("Claimed" in mcp("path_lock", {"session": "TSTPLAT-P2", "path": P, "purpose": "helping on feat/x"}), ""), True),
        ("P2 edits services/web/b.ts after joining", lambda: chk("TSTPLAT-P2", f"{P}/services/web/b.ts", "edit", P, PLAT, "feat/x"), True),
        ("P3 git checkout in platform",              lambda: chk("TSTPLAT-P3", P, "branch", P, PLAT, "feat/x"), False),
        # drift: the checkout moved under a session
        ("D1 edits on branch feature",               lambda: chk("TSTDRFT-D1", f"{D}/a.ts", "edit", D, COOP, "feature"), True),
        ("D1 edits, checkout now on main (drift)",   lambda: chk("TSTDRFT-D1", f"{D}/a.ts", "edit", D, COOP, "main"), False),
        ("D1 retries (shown once)",                  lambda: chk("TSTDRFT-D1", f"{D}/a.ts", "edit", D, COOP, "main"), True),
        # exclusive claims, opt-in
        ("E1 claims services exclusively",           lambda: ("Claimed" in mcp("path_lock", {"session": "TSTEXCL-E1", "path": f"{E}/services", "purpose": "big refactor", "exclusive": True}), ""), True),
        ("E2 edits inside the exclusive claim",      lambda: chk("TSTEXCL-E2", f"{E}/services/x.ts", "edit", E, COOP), False),
        ("E2 edits outside it",                      lambda: chk("TSTEXCL-E2", f"{E}/web/y.ts", "edit", E, COOP), True),
        # Windows paths through the same rules
        ("W1 edits C:\\Users\\T\\coop\\web\\a.ts",   lambda: chk("TSTWIN0-W1", "C:\\Users\\T\\coop\\web\\a.ts", "edit", W, COOP), True),
        ("W2 same file, other case and slashes",     lambda: chk("TSTWIN0-W2", "c:/users/t/COOP/web/a.ts", "edit", W, COOP), False),
        ("W2 other file",                            lambda: chk("TSTWIN0-W2", "C:/Users/T/coop/api/b.ts", "edit", W, COOP), True),
    ]
    bad = 0
    for label, fn, want in cases:
        got, kind = fn()
        ok = got == want
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {label:44} -> {'allowed' if got else 'stopped'}{(' (' + kind + ')') if kind else ''}")
    for s in SESS:
        post("/session/end", {"session_id": s})
    print("ALL OK" if not bad else f"{bad} FAILURES")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
