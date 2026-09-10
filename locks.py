"""Path locks between Claude sessions.

Why: on 2026-09-10 two sessions shared /Users/artem/Projects/speechify/agents/platform/1/platform. One checked
out its branch sixteen seconds after the other committed, and the second then reported a Greptile score for
the first one's commit. Neither had done anything wrong by its own lights; nothing told either that the
other was there.

Model:
  * A lock is on a PATH, never on a project. The same repo checked out in platform/1 and platform/2 is two
    independent folders, and work in one never blocks the other.
  * Paths nest. Two locks conflict when one path contains the other and they belong to different sessions.
  * Locks come from activity as well as from asking. The PreToolUse guard leases the directory of every file
    a session edits, and needs the whole checkout root for git commands that move HEAD or rewrite the tree.
    So two sessions can edit different parts of one checkout, but neither can switch its branch while the
    other is active in it.
  * Leases lapse LEASE_TTL after the last activity; explicit locks after their own ttl. SessionEnd releases
    everything a session holds.

Single writer (the server process) behind one mutex; persisted to a JSON file so a restart keeps them.
"""
from __future__ import annotations

import json
import os
import threading
import time

import pathkey

STORE = os.environ.get("LESSONS_LOCKS_FILE", "/data/locks.json")
LEASE_TTL = float(os.environ.get("LESSONS_LEASE_TTL", str(30 * 60)))
EXPLICIT_TTL = float(os.environ.get("LESSONS_LOCK_TTL", str(120 * 60)))

_mu = threading.Lock()
_locks: list[dict] = []          # {path, session, kind: lease|lock, purpose, since, last, expires, root, remote, branch}
_checkouts: dict[str, dict] = {}  # root -> {remote, branch, last_seen}
_loaded = False


def same_session(a: str | None, b: str | None) -> bool:
    """Session ids reach this table at different lengths: the guard sends the first 12 characters of the real id,
    while a model calling path_lock passes whatever it saw (8 characters in status lines, 12 at session start,
    or the full UUID). On 2026-09-10 session 7b489935 passed 8 and was blocked by its own lease. Treat one id as
    the same session when it is a prefix of the other, at least 8 characters long."""
    if not a or not b:
        return False
    a, b = a.strip().lower(), b.strip().lower()
    n = min(len(a), len(b))
    return n >= 8 and a[:n] == b[:n]


def norm(path: str) -> str:
    """Canonical display form (forward slashes, drive upper-case). Comparisons go through pathkey, which is
    case-insensitive for Windows paths: this runs in a Linux container whose os.path would not be."""
    return pathkey.canon(path or "/", host_windows=False) or "/"


def contains(parent: str, child: str) -> bool:
    return pathkey.contains(parent, child)


def overlaps(a: str, b: str) -> bool:
    return pathkey.overlaps(a, b)


def _load() -> None:
    global _loaded, _locks, _checkouts
    if _loaded:
        return
    _loaded = True
    try:
        d = json.load(open(STORE))
        _locks, _checkouts = d.get("locks", []), d.get("checkouts", {})
    except Exception:
        _locks, _checkouts = [], {}


def _save() -> None:
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"locks": _locks, "checkouts": _checkouts}, fh)
        os.replace(tmp, STORE)
    except Exception:
        pass


def _gc(now: float) -> None:
    _locks[:] = [l for l in _locks if l["expires"] > now]


def _view(l: dict, now: float) -> dict:
    return {**l, "idle_s": round(now - l["last"]), "expires_in_s": round(l["expires"] - now)}


def conflicts(session: str, path: str, now: float | None = None) -> list[dict]:
    now = now or time.time()
    return [_view(l, now) for l in _locks if not same_session(l["session"], session) and overlaps(l["path"], path)]


def free_checkouts(remote: str | None, exclude_root: str | None, now: float, session: str | None = None) -> list[dict]:
    """Other folders holding the same repo that nobody is active in: where a blocked session can go instead."""
    if not remote:
        return []
    out = []
    for root, info in _checkouts.items():
        if info.get("remote") != remote or pathkey.key(root) == pathkey.key(exclude_root or ""):
            continue
        busy = [l for l in _locks if overlaps(l["path"], root) and not same_session(l["session"], session)]
        out.append({"root": root, "branch": info.get("branch"), "busy_by": sorted({l["session"] for l in busy}) or None})
    out.sort(key=lambda c: (c["busy_by"] is not None, c["root"]))
    return out


def check(session: str, path: str, *, whole_checkout: bool = False, root: str | None = None,
          remote: str | None = None, branch: str | None = None, lease: bool = True) -> dict:
    """The guard's question: may `session` mutate `path`? When allowed and `lease`, record the activity."""
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        if root:
            _checkouts[norm(root)] = {"remote": remote, "branch": branch, "last_seen": now}
        target = norm(root if (whole_checkout and root) else path)
        found = conflicts(session, target, now)
        if found:
            _save()
            return {"allowed": False, "target": target, "whole_checkout": whole_checkout, "holders": found,
                    "free_checkouts": free_checkouts(remote, root, now, session)}
        if lease:
            mine = next((l for l in _locks if same_session(l["session"], session) and contains(l["path"], target)), None)
            if mine:
                mine["last"] = now
                mine["expires"] = max(mine["expires"], now + (LEASE_TTL if mine["kind"] == "lease" else 0))
            else:
                _locks.append({"path": target, "session": session, "kind": "lease", "purpose": None,
                               "since": now, "last": now, "expires": now + LEASE_TTL,
                               "root": norm(root) if root else None, "remote": remote, "branch": branch})
        _save()
        return {"allowed": True, "target": target, "whole_checkout": whole_checkout}


def acquire(session: str, path: str, purpose: str = "", ttl_s: float | None = None, force: bool = False,
            root: str | None = None, remote: str | None = None, branch: str | None = None) -> dict:
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        target = norm(path)
        found = conflicts(session, target, now)
        if found and not force:
            return {"granted": False, "path": target, "holders": found,
                    "free_checkouts": free_checkouts(remote, root, now, session)}
        stolen = []
        if found and force:
            stolen = found
            _locks[:] = [l for l in _locks if not (not same_session(l["session"], session) and overlaps(l["path"], target))]
        _locks[:] = [l for l in _locks if not (same_session(l["session"], session) and contains(target, l["path"]))]
        _locks.append({"path": target, "session": session, "kind": "lock", "purpose": purpose or None,
                       "since": now, "last": now, "expires": now + (ttl_s or EXPLICIT_TTL),
                       "root": norm(root) if root else None, "remote": remote, "branch": branch})
        _save()
        return {"granted": True, "path": target, "expires_in_s": round(ttl_s or EXPLICIT_TTL), "stolen_from": stolen or None}


def release(session: str, path: str | None = None) -> list[dict]:
    """Release this session's locks under `path`, or all of them when path is None."""
    now = time.time()
    with _mu:
        _load()
        gone = [l for l in _locks if same_session(l["session"], session) and (path is None or contains(norm(path), l["path"]))]
        _locks[:] = [l for l in _locks if l not in gone]
        _save()
        return [_view(l, now) for l in gone]


def listing() -> list[dict]:
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        return [_view(l, now) for l in sorted(_locks, key=lambda l: (l["path"], l["since"]))]
