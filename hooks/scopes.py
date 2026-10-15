"""Path -> memory scopes. Shared by every hook so the mapping lives in one place."""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re
import subprocess

CONFIG = os.environ.get("LESSONS_SCOPES_CONFIG") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scopes.json")
_REMOTE = re.compile(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$")
_memo: dict[str, tuple[str, str]] = {}


def _config() -> dict:
    try:
        with open(CONFIG) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"paths": [{"match": "/Projects/speechify(/|$)", "org": "org:speechify"},
                          {"match": "/Projects/wywallet-full(/|$)", "org": "org:wywallet"}]}


# kept for callers that build org roots on this Mac (recent_sessions): the path rules as compiled regexes
ORGS = [(re.compile(r["match"]), r["org"]) for r in _config().get("paths", [])]


def _git(path: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _existing_dir(path: str) -> str:
    d = os.path.abspath(path or os.getcwd())
    while d and not os.path.isdir(d) and os.path.dirname(d) != d:
        d = os.path.dirname(d)
    return d


def owner_name(remote: str) -> str:
    """'git@github.com:SpeechifyInc/platform.git' or 'https://github.com/SpeechifyInc/platform' -> 'SpeechifyInc/platform'."""
    m = _REMOTE.search(remote.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def detect(path: str) -> tuple[str, str]:
    """(repo scope, org scope) for a path, from its git remote when it has one. Memoized per process."""
    d = _existing_dir(path)
    if d in _memo:
        return _memo[d]
    cfg = _config()
    top = _git(d, "rev-parse", "--show-toplevel")
    remote = owner_name(_git(top, "remote", "get-url", "origin")) if top else ""
    if remote:
        repo = cfg.get("repo_aliases", {}).get(remote) or "repo:" + remote.split("/", 1)[1]
        org = next((r["org"] for r in cfg.get("remotes", []) if remote.lower().startswith(r["match"].lower())), None)
    else:
        repo = "repo:" + os.path.basename(top) if top else "dir:" + os.path.basename(d)
        org = None
    if not org:
        p = d.replace("\\", "/")
        org = next((r["org"] for r in cfg.get("paths", []) if re.search(r["match"], p, re.I)), "org:side-projects")
    _memo[d] = (repo, org)
    return repo, org


def org_for(path: str) -> str:
    return detect(path)[1]


def repo_for(path: str) -> str:
    return detect(path)[0]


def scopes_for(path: str) -> str:
    return f"{repo_for(path)},{org_for(path)}"


# Paths and repo names a prompt can mention, mapping to a scope the session may not be in.
MENTIONS = [
    (re.compile(r"/Projects/speechify(?:/agents/platform/\d)?/platform\b|SpeechifyInc/platform|\bplatform repo\b"),
     "repo:platform,org:speechify"),
    (re.compile(r"/Projects/wywallet-full/backend\b"), "repo:backend,org:wywallet"),
    (re.compile(r"/Projects/wywallet-full/mobile-app\b"), "repo:mobile-app,org:wywallet"),
    (re.compile(r"/Projects/wywallet-full/wynwallet-landing\b"), "repo:wynwallet-landing,org:wywallet"),
    (re.compile(r"/Projects/TruthSystems/charter\b|TruthSystems/charter\b"), "repo:charter,org:truthsystems"),
    (re.compile(r"lastmile-macd|arshtepe/persona\b"), "repo:persona,org:side-projects"),
    (re.compile(r"mutuals\.life"), "org:side-projects"),
]


def mentioned_scopes(text: str) -> list[str]:
    found = []
    for rx, scope in MENTIONS:
        if rx.search(text or ""):
            for s in scope.split(","):
                if s not in found:
                    found.append(s)
    return found


_CD = re.compile(r"(?:^|\s|;|&&)cd\s+(\"?)((?:/|[A-Za-z]:[\\/])[^\s\";&]+)\1")


def dirs_in(content) -> list[str]:
    """Folders one transcript message's tool calls act in: file paths it reads or edits, and `cd <abs dir>`."""
    out = []
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "tool_use":
            inp = b.get("input") or {}
            for k in ("file_path", "path", "notebook_path"):
                v = inp.get(k)
                if isinstance(v, str) and (v.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", v)):
                    out.append(os.path.dirname(v))
            cmd = inp.get("command")
            if isinstance(cmd, str):
                out += [m.group(2) for m in _CD.finditer(cmd)]
    return out


def work_roots(touched) -> list[str]:
    """Git repos the session worked in, most-touched first (touched: Counter of folders). The terminal folder is
    weak evidence: on 2026-09-10 a session opened in mobile-app spent its day in platform, and on 2026-10-08 a
    session opened there filed eight memex and timesheet handoffs under repo:mobile-app."""
    roots: list[str] = []
    for d, _ in touched.most_common(12):
        top = _git(d, "rev-parse", "--show-toplevel") if os.path.isdir(d) else ""
        if top and top not in roots:
            roots.append(top)
    return roots


def account_email() -> str:
    """The Claude account of the running process: CLAUDE_CONFIG_DIR's .claude.json, else ~/.claude.json."""
    import json
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    path = os.path.join(d, ".claude.json") if d else os.path.expanduser("~/.claude.json")
    try:
        with open(path) as fh:
            return ((json.load(fh).get("oauthAccount") or {}).get("emailAddress") or "").lower()
    except (OSError, ValueError):
        return ""


def domain_for(path: str, email: str | None = None) -> str:
    """The memory domain of a session (scopes.json "domains"): by its account's email suffix or its project's org.
    "" when it is in none. A domain session gets only that domain's memories plus global ones (server.domain_filter)."""
    domains = _config().get("domains") or {}
    if not domains:
        return ""
    email = account_email() if email is None else email.lower()
    try:
        org = org_for(path) if path else ""
    except Exception:  # noqa: BLE001  a broken checkout must not break the hook
        org = ""
    for name, d in domains.items():
        if email and any(email.endswith(a.lower()) for a in d.get("accounts", [])):
            return name
        if org and org in d.get("orgs", []):
            return name
    return ""

