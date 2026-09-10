"""Coordination between Claude sessions sharing checkouts. Cooperative, not a mutex.

Any number of sessions may work in the same checkout at once: one on the frontend and one on the backend, or
two in the same folder on different files. Only what actually interrupts another session is stopped:

  same_file      another session edited this exact file within FILE_WINDOW: concurrent edits clobber.
  busy_checkout  a branch-changing git command (checkout, switch, rebase, reset, pull, merge, stash, clean...)
                 while another session is active in the checkout: it swaps the files under them. Wait, or work
                 in a worktree or another clone.
  stage_all      `git add -A` / `commit -a` while another session is active: it would commit their half-done
                 work. Staging explicit paths is always fine.
  switching      another session's branch change is in progress here (SWITCH_WINDOW after it was allowed).
  drift          this session worked here on branch X, and the checkout is now on Y: someone switched it, maybe
                 Artem by hand. Stopped once so it looks before carrying on.
  exclusive      another session holds an explicit exclusive claim on the path (rare, opt-in).
  per_branch     only in repos policy.json marks per_branch (platform): changes there are made one branch per
                 ticket, so a session may change files in a checkout another session is active in only after
                 joining it with path_lock. Without that it is almost always about to work on the wrong branch.

Claims made with path_lock are shared by default: they say "I'm working on services/llm: PLA-11912", count as
activity (so they hold off branch switches), and block nobody's edits.

Paths are per folder, never per project: the same repo in platform/1 and platform/2 never interact.
History: the first version (2026-09-10 morning) leased directories exclusively and blocked a whole checkout for
any branch op. Artem: "it shouldn't be like java lock, sessions should be able to cooperate in same project".
"""
from __future__ import annotations

import json
import os
import threading
import time

import pathkey

STORE = os.environ.get("LESSONS_LOCKS_FILE", "/data/locks.json")
ACTIVE_WINDOW = float(os.environ.get("LESSONS_ACTIVE_WINDOW", str(15 * 60)))   # "working here" = changed something
FILE_WINDOW = float(os.environ.get("LESSONS_FILE_WINDOW", str(10 * 60)))
SWITCH_WINDOW = float(os.environ.get("LESSONS_SWITCH_WINDOW", "120"))
CLAIM_TTL = float(os.environ.get("LESSONS_LOCK_TTL", str(120 * 60)))
BRANCH_OPS = {"branch"}
POLICY_FILE = os.environ.get("LESSONS_POLICY_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "policy.json"))


def _policy() -> dict:
    try:
        return json.load(open(POLICY_FILE))
    except Exception:
        return {"repos": [], "default": "cooperative"}


def mode_for(remote: str | None) -> tuple[str, str | None]:
    p = _policy()
    for r in p.get("repos", []):
        if remote and r.get("match") and r["match"] in remote:
            return r.get("mode", "cooperative"), r.get("why")
    return p.get("default", "cooperative"), None

_mu = threading.Lock()
_st: dict = {"activity": [], "claims": [], "switching": {}, "last_branch": {}, "checkouts": {}}
_loaded = False


def same_session(a: str | None, b: str | None) -> bool:
    """Ids reach here at different lengths (the guard sends 12 chars, a model passes 8, 12 or a full UUID). On
    2026-09-10 a session passed 8 and was blocked by its own lease. Same session when one is a prefix of the
    other over at least 8 characters."""
    if not a or not b:
        return False
    a, b = a.strip().lower(), b.strip().lower()
    n = min(len(a), len(b))
    return n >= 8 and a[:n] == b[:n]


def norm(path: str) -> str:
    return pathkey.canon(path or "/", host_windows=False) or "/"


def contains(parent: str, child: str) -> bool:
    return pathkey.contains(parent, child)


def overlaps(a: str, b: str) -> bool:
    return pathkey.overlaps(a, b)


def _load() -> None:
    global _loaded, _st
    if _loaded:
        return
    _loaded = True
    try:
        d = json.load(open(STORE))
        if "activity" in d:                      # older files held {"locks", "checkouts"}: start fresh but keep checkouts
            _st.update(d)
        else:
            _st["checkouts"] = d.get("checkouts", {})
    except Exception:
        pass


def _save() -> None:
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(_st, fh)
        os.replace(tmp, STORE)
    except Exception:
        pass


def _gc(now: float) -> None:
    keep = max(ACTIVE_WINDOW, FILE_WINDOW)
    _st["activity"] = [a for a in _st["activity"] if now - a["t"] < keep]
    _st["claims"] = [c for c in _st["claims"] if c["expires"] > now]
    _st["switching"] = {r: s for r, s in _st["switching"].items() if s["until"] > now}


def _lb_key(session: str, root: str) -> str:
    return f"{session[:12].lower()}|{pathkey.key(root)}"


def _others_active(session: str, root: str, now: float) -> dict[str, dict]:
    """Other sessions working in this checkout: recent changes, or a live claim inside it."""
    out: dict[str, dict] = {}
    for a in _st["activity"]:
        if a["root"] and pathkey.key(a["root"]) == pathkey.key(root) and not same_session(a["session"], session) \
                and now - a["t"] < ACTIVE_WINDOW:
            o = out.setdefault(a["session"], {"session": a["session"], "last": 0, "paths": set(), "claims": []})
            o["last"] = max(o["last"], a["t"])
            if a.get("path"):
                o["paths"].add(a["path"])
    for c in _st["claims"]:
        if not same_session(c["session"], session) and overlaps(c["path"], root):
            o = out.setdefault(c["session"], {"session": c["session"], "last": c["since"], "paths": set(), "claims": []})
            o["claims"].append({"path": c["path"], "purpose": c.get("purpose"), "exclusive": c.get("exclusive")})
    for o in out.values():
        o["paths"] = sorted(o["paths"])[-6:]
        o["idle_s"] = round(now - o["last"])
    return out


def free_checkouts(remote: str | None, exclude_root: str | None, session: str | None, now: float) -> list[dict]:
    if not remote:
        return []
    out = []
    for root, info in _st["checkouts"].items():
        if info.get("remote") != remote or pathkey.key(root) == pathkey.key(exclude_root or ""):
            continue
        busy = sorted(_others_active(session or "", root, now))
        out.append({"root": root, "branch": info.get("branch"), "busy_by": busy or None})
    out.sort(key=lambda c: (c["busy_by"] is not None, c["root"]))
    return out


def check(session: str, targets: list[dict]) -> dict:
    """targets: [{path, root, remote, branch, op: edit|branch|stage_all|index, why}]. Records what is allowed as
    activity; returns {"allowed": bool, "denials": [...]}."""
    now = time.time()
    denials = []
    with _mu:
        _load()
        _gc(now)
        for t in targets:
            root, path, op, branch = norm(t.get("root") or t.get("path")), norm(t.get("path")), t.get("op") or "edit", t.get("branch")
            if t.get("root"):
                _st["checkouts"][root] = {"remote": t.get("remote"), "branch": branch, "last_seen": now}
            sw = _st["switching"].get(root)
            if sw and not same_session(sw["session"], session):
                denials.append({"type": "switching", "root": root, "path": path, "by": sw["session"],
                                "wait_s": round(sw["until"] - now), "why": sw.get("why")})
                continue
            # drift: the checkout moved to another branch since this session last worked here
            lk = _lb_key(session, root)
            prev = _st["last_branch"].get(lk)
            if branch and prev and prev != branch and op != "branch":
                _st["last_branch"][lk] = branch        # stopped once; the retry goes through
                denials.append({"type": "drift", "root": root, "path": path, "from": prev, "to": branch,
                                "by": (_st["switching"].get(root) or {}).get("session")})
                continue
            others = _others_active(session, root, now)
            if op == "branch" and others:
                denials.append({"type": "busy_checkout", "root": root, "path": path, "holders": list(others.values()),
                                "why": t.get("why"), "branch": branch,
                                "free_checkouts": free_checkouts(t.get("remote"), root, session, now)})
                continue
            if op == "stage_all" and others:
                denials.append({"type": "stage_all", "root": root, "path": path, "holders": list(others.values()),
                                "why": t.get("why")})
                continue
            mode, mode_why = mode_for(t.get("remote"))
            if mode == "per_branch" and op in ("edit", "index", "stage_all") and others:
                joined = any(same_session(c["session"], session) and overlaps(c["path"], root) for c in _st["claims"]) \
                    or any(same_session(a["session"], session) and a["root"] and pathkey.key(a["root"]) == pathkey.key(root)
                           and now - a["t"] < ACTIVE_WINDOW for a in _st["activity"])
                if not joined:
                    denials.append({"type": "per_branch", "root": root, "path": path, "branch": branch,
                                    "holders": list(others.values()), "why": mode_why,
                                    "free_checkouts": free_checkouts(t.get("remote"), root, session, now)})
                    continue
            if op == "edit":
                ex = [c for c in _st["claims"] if c.get("exclusive") and not same_session(c["session"], session)
                      and overlaps(c["path"], path)]
                if ex:
                    denials.append({"type": "exclusive", "root": root, "path": path,
                                    "holders": [{"session": c["session"], "claims": [c], "paths": [], "idle_s": 0} for c in ex]})
                    continue
                clash = [a for a in _st["activity"] if a.get("path") and pathkey.key(a["path"]) == pathkey.key(path)
                         and not same_session(a["session"], session) and now - a["t"] < FILE_WINDOW and a["op"] == "edit"]
                if clash:
                    c = max(clash, key=lambda a: a["t"])
                    denials.append({"type": "same_file", "root": root, "path": path, "by": c["session"],
                                    "ago_s": round(now - c["t"]), "wait_s": round(FILE_WINDOW - (now - c["t"]))})
                    continue
            # allowed: record it
            _st["activity"].append({"session": session[:12], "root": root, "path": path if op == "edit" else None,
                                    "op": op, "branch": branch, "t": now})
            if op == "branch":
                _st["switching"][root] = {"session": session[:12], "until": now + SWITCH_WINDOW, "why": t.get("why")}
                _st["last_branch"][lk] = None       # our own switch: next observation just records the new branch
            elif branch:
                _st["last_branch"][lk] = branch
        _save()
    return {"allowed": not denials, "denials": denials}


def claim(session: str, path: str, purpose: str = "", ttl_s: float | None = None, exclusive: bool = False,
          force: bool = False, require_free: bool = False) -> dict:
    """require_free: grant only if no other session is working in or claiming the path, checked and claimed under
    one mutex, so two sessions asking tools/workspace.py for a checkout at the same moment never get the same one."""
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        target = norm(path)
        if require_free:
            busy = _others_active(session, target, now)
            if busy:
                return {"granted": False, "path": target, "blocking": [
                    {"session": b["session"], "path": target, "purpose": "working here", "exclusive": False} for b in busy.values()]}
        blocking = [c for c in _st["claims"] if not same_session(c["session"], session) and overlaps(c["path"], target)
                    and (c.get("exclusive") or exclusive)]
        if exclusive:                               # an exclusive claim also needs nobody else editing inside it
            for a in _st["activity"]:
                if a.get("path") and not same_session(a["session"], session) and contains(target, a["path"]) \
                        and now - a["t"] < ACTIVE_WINDOW:
                    blocking.append({"session": a["session"], "path": a["path"], "purpose": "recent edits", "exclusive": False})
        if blocking and not force:
            return {"granted": False, "path": target, "blocking": blocking}
        if force:
            _st["claims"] = [c for c in _st["claims"] if same_session(c["session"], session) or not overlaps(c["path"], target)]
        _st["claims"] = [c for c in _st["claims"] if not (same_session(c["session"], session) and pathkey.key(c["path"]) == pathkey.key(target))]
        co = next((r for r in _st["checkouts"] if contains(r, target)), None)
        _st["claims"].append({"session": session[:12], "path": target, "root": co, "purpose": purpose or None,
                              "exclusive": bool(exclusive), "since": now, "expires": now + (ttl_s or CLAIM_TTL)})
        _save()
        return {"granted": True, "path": target, "exclusive": bool(exclusive), "forced_over": blocking if force else None,
                "expires_in_s": round(ttl_s or CLAIM_TTL)}


def release(session: str, path: str | None = None) -> dict:
    with _mu:
        _load()
        gone = [c for c in _st["claims"] if same_session(c["session"], session) and (path is None or contains(norm(path), c["path"]))]
        _st["claims"] = [c for c in _st["claims"] if c not in gone]
        if path is None:                            # session end: it is no longer working anywhere
            _st["activity"] = [a for a in _st["activity"] if not same_session(a["session"], session)]
            _st["last_branch"] = {k: v for k, v in _st["last_branch"].items() if not same_session(k.split("|")[0], session)}
            _st["switching"] = {r: s for r, s in _st["switching"].items() if not same_session(s["session"], session)}
        _save()
        return {"claims": [c["path"] for c in gone]}


def status(path: str | None = None, session: str | None = None) -> list[dict]:
    """Per checkout: branch, who is working in it and where, claims, and whether a branch switch would be allowed."""
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        roots = [r for r in _st["checkouts"] if path is None or overlaps(r, norm(path))]
        out = []
        for r in roots:
            everyone = _others_active("", r, now)
            if not everyone and path is None:
                continue
            others = _others_active(session or "", r, now)
            sw = _st["switching"].get(r)
            out.append({"root": r, "branch": _st["checkouts"][r].get("branch"), "working": list(everyone.values()),
                        "switch_allowed_now": not others and not (sw and not same_session(sw["session"], session or "")),
                        "switching": sw})
        return out


def listing() -> list[dict]:
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        return [dict(c, expires_in_s=round(c["expires"] - now)) for c in _st["claims"]]
