"""Memories delivered at the action they are about, by the path guard (PreToolUse), not at session start.

A memory can carry `on` patterns:
    bash:<regex>        the whole Bash command text matching the regex (case-insensitive), quoted text included:
                        for content rules, e.g. bash:EXTERNAL_QUERY inside a `bq query "..."`
    cmd:<regex>         a command the Bash call actually runs, e.g. cmd:\\bgit\\s+push\\b. Heredoc bodies, quoted
                        strings and comments are dropped first, so a JSON file, an echo or a commit message that
                        merely mentions "git checkout" does not fire it (2026-10-08: two log-writing heredocs were
                        stopped by the branch-switch rule)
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


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_QUOTED = re.compile(r"\$?'[^']*'|\"(?:\\.|[^\"\\])*\"")
_COMMENT = re.compile(r"(^|\s)#.*$", re.M)
_SPLIT = re.compile(r"\|\||&&|[;|&\n]")


def executed(cmd: str) -> list[str]:
    """The commands a Bash call runs, without the text it only carries: heredoc bodies, quoted strings, comments.
    `bash -c "git checkout x"` is lost by this, which is the accepted cost of not firing on every mention."""
    lines, out, ends = (cmd or "").replace("\r\n", "\n").split("\n"), [], []
    for ln in lines:
        if ends:                                  # inside a heredoc body: skip to its delimiter line
            if ln.strip() == ends[0]:
                ends.pop(0)
            continue
        ends += [m.group(2) for m in _HEREDOC.finditer(ln)]
        out.append(_HEREDOC.sub(" ", ln))
    text = _COMMENT.sub(" ", _QUOTED.sub(" Q ", "\n".join(out)))
    return [normalize(s).strip() for s in _SPLIT.split(text) if s.strip()]


def _cache_path() -> str:
    return os.path.join(STATE, "action-rules.json")


def _stale(path: str) -> list[dict]:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def _age(path: str) -> float:
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return float("inf")


def load(server: str) -> list[dict]:
    """The rule list, fetched at most once a minute per machine. A fetch that fails also waits out the minute: on
    2026-12-09 a slow server timed the fetch out, nothing marked the attempt, and every tool call of ~25 sessions
    asked again (568 requests in 30 min, each queued behind the last, median 12.7 min) until the server stalled."""
    path = _cache_path()
    tried = path + ".tried"
    if _age(path) < CACHE_TTL or _age(tried) < CACHE_TTL:
        return _stale(path)
    try:                                  # claim this refresh, so the other hooks keep the old list meanwhile
        os.makedirs(STATE, exist_ok=True)
        with open(tried, "w"):
            pass
    except OSError:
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
        return _stale(path)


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
            if kind == "cmd" and tool == "Bash" and any(re.search(pat, c, re.I) for c in executed(inp.get("command") or "")):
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


def render(rules: list[dict], before: bool, skills: list[str] | None = None) -> str:
    if before and skills:
        head = ("Memory for what you are about to do. It names a skill: load it now with the Skill tool (" +
                ", ".join(f"skill: {n}" for n in skills) + ") and follow it, then run this call again. File edits stay "
                "stopped until the skill is loaded; retrying the edit without loading it will be stopped again.")
    else:
        head = ("Memory for what you are about to do. Read it, then run the same call again: this stops once per rule per "
                "session." if before else "Memory for what you just did:")
    return head + "\n\n" + "\n\n".join(r.get("text") or f"- [{r['id']}] {r.get('trigger', '')}" for r in rules)


# A rule that says "load the <name> skill" is not done by reading it. On 2026-09-15 (8c0030cc, PLA-11795) the guard
# delivered "Load the ship-platform-feature skill" at the first platform edit; the session retried the edit 24s later,
# never loaded the skill, and ended with code and tests but no commit and no PR. So such a rule keeps stopping file
# edits until the transcript shows the skill loaded, at most MAX_SKILL_STOPS times: a guard must never wedge a session.
SKILL_REF = re.compile(r"\bload (?:the )?`?([a-z0-9][a-z0-9_-]*)`? skill\b", re.I)
MAX_SKILL_STOPS = 3


def skills_named(rules: list[dict]) -> list[str]:
    out = []
    for r in rules:
        if r.get("skill") and str(r["skill"]).lower() not in out:     # a synced skill memory says so outright
            out.append(str(r["skill"]).lower())
        for name in SKILL_REF.findall(" ".join(str(r.get(k) or "") for k in ("text", "rule"))):
            if name.lower() not in out:
                out.append(name.lower())
    return out


def skill_installed(name: str, cwd: str) -> bool:
    """Only a skill this session can actually load is required: the account's config dir, ~/.claude, or the repo's
    own .claude/skills."""
    roots = [os.environ.get("CLAUDE_CONFIG_DIR") or "", os.path.expanduser("~/.claude")]
    d = os.path.abspath(cwd or os.getcwd())
    while True:
        roots.append(os.path.join(d, ".claude"))
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return any(r and os.path.isfile(os.path.join(r, "skills", name, "SKILL.md")) for r in roots)


def skill_loaded(transcript_path: str, name: str) -> bool:
    """The Skill tool called for it, or the person typed /<name>."""
    try:
        with open(transcript_path, errors="ignore") as fh:
            text = fh.read()
    except (OSError, TypeError):
        return False
    n = re.escape(name)
    return bool(re.search(r'"skill"\s*:\s*"(?:[^"]*:)?' + n + '"', text) or
                re.search(r"<command-name>/?" + n + r"</command-name>", text) or
                re.search(r"Base directory for this skill: [^\n\"]*/" + n + r"\b", text))


def _skills_path(session: str) -> str:
    return os.path.join(STATE, "skills", hashlib.sha1((session or "nosession").encode()).hexdigest()[:16] + ".json")


def _skills_state(session: str) -> dict:
    try:
        with open(_skills_path(session)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save_skills(session: str, state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_skills_path(session)), exist_ok=True)
        with open(_skills_path(session), "w") as fh:
            json.dump(state, fh)
    except OSError:
        pass


def require_skills(session: str, rules: list[dict], cwd: str) -> list[str]:
    """Record the installed skills these delivered rules name; returns them."""
    names = [n for n in skills_named(rules) if skill_installed(n, cwd)]
    if names:
        state = _skills_state(session)
        for n in names:
            state.setdefault(n, {"since": time.time(), "stops": 1, "rules": [r["id"][:8] for r in rules]})
        _save_skills(session, state)
    return names


def skill_block(session: str, tool: str, transcript_path: str) -> str | None:
    """A stop message while a required skill is still not loaded, for file edits only."""
    if tool not in FILE_TOOLS:
        return None
    state = _skills_state(session)
    waiting = [n for n, v in state.items() if not v.get("loaded") and v.get("stops", 0) < MAX_SKILL_STOPS]
    if not waiting:
        return None
    for n in waiting:
        if skill_loaded(transcript_path, n):
            state[n]["loaded"] = time.time()
    still = [n for n in waiting if not state[n].get("loaded")]
    for n in still:
        state[n]["stops"] = state[n].get("stops", 0) + 1
    _save_skills(session, state)
    if not still:
        return None
    return ("STOP: this edit needs the " + ", ".join(f"`{n}`" for n in still) + " skill loaded first, as the memory "
            "delivered at your first edit here said. Call the Skill tool with " +
            ", ".join(f"skill: {n}" for n in still) + ", follow its flow, then make the edit again. (Stopped "
            f"{max(state[n]['stops'] for n in still)} of {MAX_SKILL_STOPS} times; after that it lets edits through.)")
