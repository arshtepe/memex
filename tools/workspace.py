#!/usr/bin/env python3
"""Get a checkout to work in without taking one another Claude session is using.

    workspace.py acquire --repo platform --branch feat/x --session <id> --purpose "PLA-123 ..."
    workspace.py list [--repo platform]
    workspace.py release --session <id> [--path P]
    workspace.py init

Where it looks, in order:
  1. a free checkout already on the requested branch (no switch needed)
  2. a free checkout from the repo's configured pool (e.g. ~/Projects/speechify/agents/platform/N)
  3. a free clone already in ~/.memex/workspaces/<repo>/
  4. a new clone there, up to max_clones
"Free" means no other session is working in or claiming it, and no uncommitted tracked changes (someone's
unfinished work). The checkout is reserved on the server BEFORE any git command runs, atomically, so two
sessions asking at the same moment never get the same one. Config: ~/.memex/workspaces/config.json
(MEMEX_WORKSPACES_CONFIG overrides it).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth
DEFAULT_CONFIG = os.path.expanduser("~/.memex/workspaces/config.json")
DEFAULT_SPEC = {
    "_comment": "Checkouts Claude sessions may use for work. pool: existing checkouts sessions may take when nobody is working in them and they have no uncommitted changes. New clones go to <base>/<repo>/<n>, at most max_clones per repo. clone_args like --filter=blob:none keep big monorepos light. setup: commands run once in a fresh clone.",
    "base": "~/.memex/workspaces",
    "repos": {
        "platform": {"remote": "git@github.com:SpeechifyInc/platform.git", "default_branch": "main",
                     "pool": ["~/Projects/speechify/agents/platform/1/platform", "~/Projects/speechify/agents/platform/2/platform"],
                     "max_clones": 3, "clone_args": ["--filter=blob:none"], "setup": []},
        "wynwallet-app": {"remote": "git@github.com:arshtepe/wynwallet-app.git", "default_branch": "main",
                          "pool": [], "max_clones": 2, "clone_args": [], "setup": []},
    },
}


def say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def git(d: str, *args: str, check: bool = False, timeout: int = 600) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} in {d} failed: {r.stderr.strip()[:300]}")
    return r


def same_remote(a: str | None, b: str | None) -> bool:
    n = lambda u: re.sub(r"(\.git)?/?$", "", (u or "").strip().lower())  # noqa: E731
    return bool(a and b) and n(a) == n(b)


def http(method: str, path: str, body: dict | None = None) -> dict | list:
    req = urllib.request.Request(SERVER + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def load_config(path: str) -> dict:
    if not os.path.exists(path):
        raise SystemExit(f"no config at {path}; run: workspace.py init")
    cfg = json.load(open(path))
    cfg["base"] = os.path.expanduser(cfg.get("base") or os.path.dirname(path))
    for spec in cfg.get("repos", {}).values():
        spec["pool"] = [os.path.expanduser(p) for p in spec.get("pool", [])]
    return cfg


def resolve(cfg: dict, repo: str) -> tuple[str, dict]:
    if repo in cfg["repos"]:
        return repo, cfg["repos"][repo]
    for name, spec in cfg["repos"].items():
        if same_remote(spec.get("remote"), repo):
            return name, spec
    raise SystemExit(f"unknown repo {repo!r}; configured: {', '.join(cfg['repos'])}")


def clones_of(cfg: dict, name: str) -> list[str]:
    d = os.path.join(cfg["base"], name)
    if not os.path.isdir(d):
        return []
    return sorted((os.path.join(d, x) for x in os.listdir(d) if os.path.isdir(os.path.join(d, x, ".git"))),
                  key=lambda p: (len(os.path.basename(p)), os.path.basename(p)))


def describe(d: str, spec: dict, session: str | None) -> dict:
    info = {"path": d, "exists": os.path.isdir(os.path.join(d, ".git")) or os.path.isfile(os.path.join(d, ".git"))}
    if not info["exists"]:
        return info
    info["remote_ok"] = same_remote(git(d, "config", "--get", "remote.origin.url").stdout.strip(), spec["remote"])
    info["branch"] = git(d, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    info["dirty"] = len([l for l in git(d, "status", "--porcelain", "--untracked-files=no").stdout.splitlines() if l.strip()])
    try:
        st = http("GET", "/lock/status?" + urllib.parse.urlencode({"path": d, "session": session or ""}))
        mine = lambda x: bool(session) and x[:8].lower() == session[:8].lower()  # noqa: E731
        info["working"] = sorted({w["session"] for s in st for w in s.get("working", []) if not mine(w["session"])}
                                 | {p["session"] for s in st for p in s.get("present", []) if not mine(p["session"])})
    except Exception as e:
        info["working"], info["server_error"] = [], str(e)
    info["free"] = info["remote_ok"] and not info["dirty"] and not info["working"]
    return info


def prepare(d: str, branch: str | None, default: str) -> str:
    say(f"  fetching origin in {d} ...")
    git(d, "fetch", "origin", "--prune", check=True)
    branch = branch or default
    local = git(d, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    remote = git(d, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}").returncode == 0
    if local:
        git(d, "checkout", branch, check=True)
        if remote:
            r = git(d, "merge", "--ff-only", f"origin/{branch}")
            if r.returncode != 0:
                say(f"  note: {branch} has diverged from origin/{branch}; left as it was")
    elif remote:
        git(d, "checkout", "-b", branch, "--track", f"origin/{branch}", check=True)
    else:
        git(d, "checkout", "-b", branch, f"origin/{default}", check=True)
        say(f"  created {branch} from origin/{default}")
    return git(d, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def cmd_acquire(a, cfg) -> int:
    name, spec = resolve(cfg, a.repo)
    default = spec.get("default_branch", "main")
    cands = [p for p in spec.get("pool", []) if os.path.isdir(p)] + clones_of(cfg, name)
    infos = [describe(p, spec, a.session) for p in cands]
    for i in infos:
        if i.get("exists") and not i.get("free"):
            why = ("not this repo" if not i.get("remote_ok") else f"{i['dirty']} uncommitted change(s)" if i.get("dirty")
                   else f"in use by {', '.join(s[:8] for s in i['working'])}")
            say(f"  skip {i['path']} ({why})")
    free = [i for i in infos if i.get("free")]
    free.sort(key=lambda i: (i.get("branch") != (a.branch or default),))
    for i in free:
        r = http("POST", "/lock/claim", {"session_id": a.session, "path": i["path"], "purpose": a.purpose, "require_free": True})
        if not r.get("granted"):
            say(f"  lost the race for {i['path']}, trying the next one")
            continue
        try:
            br = prepare(i["path"], a.branch, default)
        except Exception as e:
            http("POST", "/lock/release", {"session_id": a.session, "path": i["path"]})
            say(f"  could not prepare {i['path']}: {e}")
            continue
        print(json.dumps({"path": i["path"], "branch": br, "reused": True}))
        say(f"Work in {i['path']} on {br}. Claimed for {a.session[:8]}; release with: workspace.py release --session {a.session[:8]} --path {i['path']}")
        return 0
    have = clones_of(cfg, name)
    if len(have) >= int(spec.get("max_clones", 2)):
        say(f"No free checkout of {name}, and {len(have)} clones already exist (max_clones {spec.get('max_clones')}). In use:")
        for i in infos:
            if i.get("exists"):
                say(f"  {i['path']} on {i.get('branch')}: " + (", ".join(s[:8] for s in i.get("working", [])) or f"{i.get('dirty')} uncommitted"))
        say("Ask Artem whether to wait, raise max_clones, or free one.")
        return 2
    used = {os.path.basename(p) for p in have}
    n = next(k for k in range(1, 1000) if str(k) not in used)
    d = os.path.join(cfg["base"], name, str(n))
    r = http("POST", "/lock/claim", {"session_id": a.session, "path": d, "purpose": a.purpose, "require_free": True})
    if not r.get("granted"):
        say(f"could not reserve {d}: {r}")
        return 2
    os.makedirs(os.path.dirname(d), exist_ok=True)
    say(f"  cloning {spec['remote']} into {d} {' '.join(spec.get('clone_args', []))} ...")
    c = subprocess.run(["git", "clone", *spec.get("clone_args", []), spec["remote"], d], capture_output=True, text=True, timeout=1800)
    if c.returncode != 0:
        http("POST", "/lock/release", {"session_id": a.session, "path": d})
        say(f"clone failed: {c.stderr.strip()[:400]}")
        return 2
    br = prepare(d, a.branch, default)
    for step in spec.get("setup", []):
        say(f"  setup: {step}")
        subprocess.run(step, shell=True, cwd=d, timeout=1800)
    print(json.dumps({"path": d, "branch": br, "reused": False}))
    say(f"Work in {d} on {br} (new clone). Claimed for {a.session[:8]}; release with: workspace.py release --session {a.session[:8]} --path {d}")
    return 0


def cmd_list(a, cfg) -> int:
    for name, spec in cfg["repos"].items():
        if a.repo and name != a.repo:
            continue
        print(f"{name}  ({spec['remote']}, max_clones {spec.get('max_clones')})")
        for p in [p for p in spec.get("pool", []) if os.path.isdir(p)] + clones_of(cfg, name):
            i = describe(p, spec, None)
            state = "FREE" if i.get("free") else ("in use by " + ", ".join(s[:8] for s in i.get("working", [])) if i.get("working")
                                                   else f"{i.get('dirty')} uncommitted" if i.get("dirty") else "other repo")
            print(f"  {p}  on {i.get('branch')}  {state}")
    return 0


def cmd_release(a, cfg) -> int:
    print(json.dumps(http("POST", "/lock/release", {"session_id": a.session, "path": a.path})))
    return 0


def cmd_init(a, cfg_path) -> int:
    base = os.path.dirname(cfg_path)
    os.makedirs(base, exist_ok=True)
    if os.path.exists(cfg_path):
        print(f"{cfg_path} exists; left untouched")
    else:
        json.dump(DEFAULT_SPEC, open(cfg_path, "w"), indent=2)
        print(f"wrote {cfg_path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("MEMEX_WORKSPACES_CONFIG") or os.environ.get("AUTOMATION_SPACE_CONFIG") or DEFAULT_CONFIG)
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("acquire")
    q.add_argument("--repo", required=True)
    q.add_argument("--branch")
    q.add_argument("--session", required=True)
    q.add_argument("--purpose", required=True)
    q2 = sub.add_parser("list")
    q2.add_argument("--repo")
    q3 = sub.add_parser("release")
    q3.add_argument("--session", required=True)
    q3.add_argument("--path")
    sub.add_parser("init")
    a = ap.parse_args()
    if a.cmd == "init":
        return cmd_init(a, a.config)
    cfg = load_config(a.config)
    return {"acquire": cmd_acquire, "list": cmd_list, "release": cmd_release}[a.cmd](a, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
