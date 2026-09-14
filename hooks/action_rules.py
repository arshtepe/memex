"""Memories delivered at the action they are about, by the path guard (PreToolUse), not at session start.

A memory can carry `on` patterns:
    bash:<regex>        a Bash command matching the regex (case-insensitive), e.g. bash:\\bgit push\\b
    edit:repo:<name>    the first Edit/Write/NotebookEdit of a file in that repo, e.g. edit:repo:platform
    edit:<regex>        an edited file path matching the regex
and a mode:
    before   stop the call once and show the rule; the retry goes through (the rule must come before the action:
             load the feature flow before the first platform edit)
    after    let the call run and add the rule as context beside its result (re-run Greptile after a push)

Why: most rules matter at one moment, and a start block that carries them all hit its cap (2026-09-11: platform
loaded 14 of 31 lessons). Tested before building: pre-tool context reaches the session, but only with the tool's
result, hence the two modes; a replay of 72 first-action moments found it would fire ~10 times and catch both
real misses (the feature flow in 7611279c, the Greptile re-run in 9ea8ec43).

Each rule is delivered once per session, and never when the prompt hook already delivered it (the same per-session
"seen" file). The rule list is cached for a minute and the guard fails open without it.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import json
import os
import re
import time
import urllib.request

STATE = os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
CACHE_TTL = 60.0
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_GIT_C = re.compile(r"\bgit\s+-C\s+(\"[^\"]*\"|'[^']*'|\S+)\s+")


def normalize(cmd: str) -> str:
    return _GIT_C.sub("git ", cmd)


def _cache_path() -> str:
    return os.path.join(STATE, "action-rules.json")


def load(server: str) -> list[dict]:
    path = _cache_path()
    try:
        if time.time() - os.path.getmtime(path) < CACHE_TTL:
            with open(path) as fh:
                return json.load(fh)
    except (OSError, ValueError):
        pass
    try:
        with urllib.request.urlopen(server + "/actions/rules", timeout=1.5) as r:
            rules = json.loads(r.read().decode())
        os.makedirs(STATE, exist_ok=True)
        tmp = path + f".{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(rules, fh)
        os.replace(tmp, path)
        return rules
    except Exception:  # noqa: BLE001  server down: a stale list beats none, none beats blocking
        try:
            with open(path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return []


def seen_path(session: str) -> str:
    # the prompt hook's per-session file of delivered memory ids (user_prompt.seen_path uses the same key)
    return os.path.join(STATE, "seen", hashlib.sha1((session or "nosession").encode()).hexdigest()[:16])


def delivered(session: str) -> set[str]:
    try:
        with open(seen_path(session)) as fh:
            return {x[:8] for x in fh.read().split()}
    except OSError:
        return set()


def mark(session: str, rules: list[dict]) -> None:
    try:
        os.makedirs(os.path.dirname(seen_path(session)), exist_ok=True)
        with open(seen_path(session), "a") as fh:
            fh.write("".join(r["id"] + "\n" for r in rules))
    except OSError:
        pass


def _repo(path: str) -> str:
    from scopes import repo_for
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    return repo_for(d or "/")


def matches(rule: dict, tool: str, inp: dict) -> bool:
    for p in rule.get("on") or []:
        kind, _, pat = p.partition(":")
        try:
            # `git -C path push` is read as `git push` (a `\bgit\s+push\b` rule missed that form on 2026-09-14)
            if kind == "bash" and tool == "Bash" and re.search(pat, normalize(inp.get("command") or ""), re.I):
                return True
            if kind == "edit" and tool in FILE_TOOLS:
                f = inp.get("file_path") or inp.get("notebook_path") or ""
                if pat.startswith("repo:") and f and _repo(f) == pat:
                    return True
                if not pat.startswith("repo:") and re.search(pat, f):
                    return True
        except re.error:
            continue
    return False


CD = re.compile(r"^\s*cd\s+(\"[^\"]+\"|'[^']+'|\S+)")


def where(tool: str, inp: dict, cwd: str) -> str:
    """The folder the call acts in: the edited file's, a leading `cd <dir>`, or the session's cwd."""
    if tool in FILE_TOOLS:
        return inp.get("file_path") or inp.get("notebook_path") or cwd
    m = CD.match(inp.get("command") or "")
    if m:
        d = os.path.expandvars(os.path.expanduser(m.group(1).strip("\"'")))
        return d if os.path.isabs(d) else os.path.join(cwd, d)
    return cwd


def in_scope(rule: dict, place: str) -> bool:
    """A repo- or org-scoped rule fires only where it belongs: the platform pre-push checklist is not for WynWallet."""
    scope = rule.get("scope") or "global"
    if scope == "global":
        return True
    from scopes import org_for
    if scope.startswith("org:"):
        return org_for(place) == scope
    return _repo(place) == scope


def pending(session: str, tool: str, inp: dict, server: str, cwd: str = "") -> list[dict]:
    """Rules matching this call, in scope where it acts, that this session has not been given yet."""
    if tool not in FILE_TOOLS and tool != "Bash":
        return []
    rules = load(server)
    if not rules:
        return []
    have = delivered(session)
    hits = [r for r in rules if r["id"][:8] not in have and matches(r, tool, inp)]
    if not hits:
        return []
    place = where(tool, inp, cwd or os.getcwd())
    return [r for r in hits if in_scope(r, place)]


def render(rules: list[dict], before: bool) -> str:
    head = ("Memory for what you are about to do. Read it, then run the same call again: this stops once per rule per "
            "session." if before else "Memory for what you just did:")
    return head + "\n\n" + "\n\n".join(r.get("text") or f"- [{r['id']}] {r.get('trigger', '')}" for r in rules)
