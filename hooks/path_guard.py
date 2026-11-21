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
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth

_DEFAULT_SKIP = ["/dev/", "/tmp/", "/private/tmp/", "/private/var/", "/var/folders/", "C:/Windows/"]
for _v in ("TEMP", "TMP", "TMPDIR"):                       # the OS temp dir, whatever it is called here
    if os.environ.get(_v):
        _DEFAULT_SKIP.append(pathkey.canon(os.environ[_v]).rstrip("/") + "/")
SKIP_PREFIXES = tuple(pathkey.key(p) for p in os.environ.get("LESSONS_GUARD_SKIP", ",".join(_DEFAULT_SKIP)).split(",") if p)
WHOLE_CHECKOUT = {"checkout", "switch", "reset", "rebase", "pull", "merge", "stash", "cherry-pick",
                  "revert", "am", "clean"}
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


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SEPARATORS = {";", "&&", "||", "|", "&", "\n"}
REDIRECT_OPS = {">", ">>", ">|", "&>", "&>>"}


def strip_heredocs(cmd: str) -> str:
    """Drop heredoc bodies before parsing. Their text is data (Python, JSON, prose), and a ">" inside one was
    read as a redirect: on 2026-09-10 a test script's body leased the terminal's repo for this session."""
    out, lines, i = [], cmd.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        delims = [m.group(2) for m in HEREDOC.finditer(line)]
        i += 1
        for d in delims:
            while i < len(lines) and lines[i].strip() != d:
                i += 1
            i += 1                       # skip the terminator line itself
    return "\n".join(out)


def tokenize(cmd: str) -> list[str] | None:
    """Quote-aware tokens with shell punctuation split out, so `echo a>b` yields ">" and a quoted "->" stays
    inside its string. None when the command cannot be parsed: then nothing is leased (a missing lease only
    fails to protect this session; a wrong one blocks somebody else)."""
    try:
        lex = shlex.shlex(strip_heredocs(cmd).replace("\n", " ; "), posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return None


def bash_targets(cmd: str, cwd: str) -> list[tuple[str, str, str]]:
    """[(path, op, why)] for the parts of a shell command that change something. op is
    edit (a file), branch (moves HEAD or rewrites the tree), stage_all (git add -A / commit -a) or index."""
    toks = tokenize(cmd)
    if toks is None:
        return []
    segs, cur = [], []
    for t in toks:
        if t in SEPARATORS:
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    out, local = [], {}
    for tok in segs:
        # VAR=value words set shell variables for the rest of the command (and `VAR=x cmd` for that command):
        # remember them so $VAR in a later path resolves. On 2026-09-10 `SP=/tmp/.../scratchpad cat > $SP/x.sh`
        # left $SP literal, and a scratchpad write was taken for an edit inside the platform checkout.
        while tok and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok[0]):
            k, v = tok[0].split("=", 1)
            local[k] = v
            tok = tok[1:]
        if local:
            tok = [re.sub(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", lambda m: local.get(m.group(1), m.group(0)), t) for t in tok]
        # redirections first, from tokens only: "> f", ">> f", "&> f", "2 > f"; ">&" and "2>&1" are fd copies
        words = []
        i = 0
        while i < len(tok):
            t = tok[i]
            if t in REDIRECT_OPS and i + 1 < len(tok):
                tgt = tok[i + 1]
                if not tgt.startswith("&"):
                    out.append((resolve(tgt, cwd), "edit", "redirect"))
                i += 2
                continue
            if t in (">&", "<", "<<", "<<<", "<&"):
                i += 2
                continue
            if t.isdigit() and i + 1 < len(tok) and tok[i + 1] in REDIRECT_OPS | {">&"}:
                i += 1                   # the fd number in "2 > file"
                continue
            words.append(t)
            i += 1
        if not words:
            continue
        cmd0 = words[0]
        if cmd0 == "cd" and len(words) > 1:
            cwd = resolve(words[1], cwd)
            if "$" in cwd or "`" in cwd:     # still unexpanded (e.g. $(...)): do not guess where we are
                return []
            continue
        if cmd0 == "git":
            gdir, i = cwd, 1
            while i < len(words) and words[i].startswith("-"):
                if words[i] == "-C" and i + 1 < len(words):
                    gdir = resolve(words[i + 1], cwd)
                    i += 2
                    continue
                i += 1
            sub = words[i] if i < len(words) else ""
            rest = words[i + 1:]
            if sub in WHOLE_CHECKOUT:
                if sub in ("checkout", "restore") and "--" in rest:
                    out += [(resolve(p, gdir), "edit", f"git {sub} -- path") for p in rest[rest.index("--") + 1:]]
                else:
                    out.append((gdir, "branch", f"git {sub}"))
            elif sub == "add" and any(a in ("-A", "--all", ".") for a in rest):
                out.append((gdir, "stage_all", "git add -A"))
            elif sub == "commit" and any(a in ("-a", "--all") or (a.startswith("-") and not a.startswith("--") and "a" in a[1:]) for a in rest):
                out.append((gdir, "stage_all", "git commit -a"))
            elif sub == "add":
                out += [(resolve(p, gdir), "index", "git add") for p in rest if not p.startswith("-")]
            continue
        if cmd0 in ("sed", "perl") and any(t == "-i" or t.startswith("-i") for t in words[1:]):
            files = [t for t in words[1:] if t and not t.startswith("-") and not re.match(r"^s[/|#]|^\d|^/.*/", t)]
            if files:
                out.append((resolve(files[-1], cwd), "edit", f"{cmd0} -i"))
        if cmd0 in ("mv", "cp", "rm", "touch", "mkdir") and len(words) > 1:
            args = [t for t in words[1:] if not t.startswith("-")]
            for a in (args if cmd0 in ("rm", "touch", "mkdir") else args[-1:]):
                out.append((resolve(a, cwd), "edit", cmd0))
        if cmd0 == "tee":
            out += [(resolve(t, cwd), "edit", "tee") for t in words[1:] if not t.startswith("-")]
    # A path that still holds $VAR or `...` cannot be placed: skip it rather than guess, since a guess lands on
    # whatever repo the terminal is in and blocks or leases the wrong checkout.
    return [t for t in out if "$" not in t[0] and "`" not in t[0]]


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    tool, inp = payload.get("tool_name") or "", payload.get("tool_input") or {}
    sess = payload.get("session_id") or ""
    if tool in ("Agent", "Task"):          # only the picker check applies to spawning an agent; nothing else here does
        try:
            import picker
            stop = picker.agent_guard(tool, inp)
        except Exception:
            stop = None
        if stop:
            Run("path_guard", payload).done(decision="picker_wrong_type", tool=tool,
                                            subagent_type=str(inp.get("subagent_type") or "")[:40])
            print(stop, file=sys.stderr)
            return 2
        return 0
    try:                                   # a skill a delivered memory told this session to load, still not loaded
        import action_rules
        stop = action_rules.skill_block(sess, tool, payload.get("transcript_path") or "")
    except Exception:
        stop = None
    if stop:
        Run("path_guard", payload).done(decision="skill_not_loaded", tool=tool)
        print(stop, file=sys.stderr)
        return 2
    try:                                   # the selector is down and this task's memories have not been picked
        import picker
        stop, decision = picker.block(sess, payload.get("transcript_path") or "", payload.get("agent_id") or "")
    except Exception:
        stop, decision = None, None
    if stop:
        Run("path_guard", payload).done(decision=decision, tool=tool)
        print(stop, file=sys.stderr)
        return 2
    if decision:
        Run("path_guard", payload).done(decision=decision, tool=tool)
    # Memories that belong to this action (action_rules.py). A "before" rule stops the call once; "after" rules are
    # added as context if the call goes ahead. Any failure here must never block the tool.
    try:
        import action_rules
        due = action_rules.pending(sess, tool, inp, SERVER, payload.get("cwd") or os.getcwd())
    except Exception:
        due = []
    before = [r for r in due if r.get("on_mode") == "before"]
    if before:
        action_rules.mark(sess, before)
        try:
            skills = action_rules.require_skills(sess, before, payload.get("cwd") or os.getcwd())
        except Exception:
            skills = []
        Run("path_guard", payload).done(decision="action_rules_before", ids=[r["id"][:8] for r in before], tool=tool,
                                        skills=skills or None)
        print(action_rules.render(before, before=True, skills=skills), file=sys.stderr)
        return 2
    if tool == "Bash":
        wait = resource_wait(sess, inp.get("command") or "")
        if wait:
            Run("path_guard", payload).done(decision="resource_wait", tool=tool, resource=wait[0])
            print(wait[1], file=sys.stderr)
            return 2
    code = check(payload, tool, inp)
    context = []
    after = [r for r in due if r.get("on_mode") != "before"]
    if code == 0 and after:
        action_rules.mark(sess, after)
        Run("path_guard", payload).done(decision="action_rules_after", ids=[r["id"][:8] for r in after], tool=tool)
        context.append(action_rules.render(after, before=False))
    if code == 0 and tool == "Bash" and inp.get("run_in_background"):
        try:                               # a background job goes on the board; see what else runs here (hooks/jobs.py)
            import jobs
            note = jobs.started(payload, inp)
        except Exception:  # noqa: BLE001
            note = ""
        if note:
            Run("path_guard", payload).done(decision="jobs_shown", tool=tool)
            context.append(note)
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "additionalContext": "\n\n".join(context)}}))
    return code


RESOURCES_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "resources.json")


def resources_needed(command: str, config: dict) -> list:
    """Declared resources whose `commands` patterns this shell command matches, unless it already queues for that
    resource itself (tools/resource.py run <name>)."""
    out = []
    for name, spec in (config.get("resources") or {}).items():
        if re.search(r"resource\.py\s+run\s+" + re.escape(name) + r"\b", command):
            continue
        for pat in spec.get("commands") or []:
            try:
                if re.search(pat, command):
                    out.append(name)
                    break
            except re.error:
                continue
    return out


def held_by_others(status: dict, session: str) -> list:
    """Holders of a resource status row that are not this session (ids compare on their first 8 characters)."""
    me = (session or "")[:8]
    return [h for h in status.get("holders") or [] if not me or (h.get("session") or "")[:8] != me]


def resource_wait(session: str, command: str):
    """(resource, message) when the command needs a resource another session holds right now, else None. Any error
    here allows the call: this guard exists to prevent a collision, never to wedge a session."""
    try:
        with open(RESOURCES_FILE) as fh:
            needed = resources_needed(command, json.load(fh))
        for name in needed:
            with urllib.request.urlopen(SERVER + "/resource/status?resource=" + name, timeout=1.5) as r:
                rows = json.loads(r.read().decode())
            row = next((x for x in rows if x.get("resource") == name), {})
            others = held_by_others(row, session)
            if others:
                h = others[0]
                return name, (
                    f"WAIT: `{name}` is held by session {h.get('session', '?')[:8]} for {h.get('held_min', '?')} min: "
                    f"{h.get('purpose') or 'no purpose given'}. Running this now would break their run and yours.\n"
                    f"Queue for it instead; this waits, holds it while the command runs and releases it after:\n"
                    f"  python3 ~/.memex/memex/tools/resource.py run {name} --session <your session id> "
                    f"--purpose \"<what>\" -- <the command>\n"
                    f"Tell Artem if the wait matters.")
    except Exception:  # noqa: BLE001
        return None
    return None


def check(payload: dict, tool: str, inp: dict) -> int:
    """Coordination with other sessions: 0 to allow, 2 (message on stderr) to stop."""
    run = Run("path_guard", payload)
    cwd = pathkey.canon(payload.get("cwd") or os.getcwd())
    raw: list[tuple[str, str, str]] = []
    if tool in ("Edit", "Write", "MultiEdit"):
        raw = [(resolve(inp.get("file_path") or "", cwd), "edit", tool)]
    elif tool == "NotebookEdit":
        raw = [(resolve(inp.get("notebook_path") or "", cwd), "edit", tool)]
    elif tool == "Bash":
        raw = bash_targets(inp.get("command") or "", cwd)
    raw = [t for t in raw if not skipped(t[0])]
    if not raw:
        run.done(decision="skipped_readonly", tool=tool)
        return 0
    targets, seen = [], set()
    for path, op, why in raw:
        root, remote, branch = repo_of(path)
        if not root:
            continue
        root = pathkey.canon(root)
        # the exact file for edits: two sessions in one folder on different files do not interrupt each other
        tpath = root if op in ("branch", "stage_all") else pathkey.canon(path)
        if (tpath, op) in seen:
            continue
        seen.add((tpath, op))
        targets.append({"path": tpath, "op": op, "root": root, "remote": remote, "branch": branch, "why": why})
    if not targets:
        run.done(decision="skipped_outside_git", tool=tool)
        return 0
    try:
        req = urllib.request.Request(SERVER + "/lock/check",
                                     data=json.dumps({"session_id": payload.get("session_id") or "",
                                                      "tool": tool, "targets": targets}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=2.5) as r:
            res = json.loads(r.read().decode())
    except Exception as e:
        run.done(decision="allowed_server_error", tool=tool, error=f"{type(e).__name__}: {e}"[:200])
        return 0
    run.set(tool=tool, targets=[f"{t['op']} {t['path']} ({t['why']})" for t in targets])
    if res.get("allowed", True):
        run.done(decision="allowed")
        return 0
    run.done(decision="denied")
    print(res.get("message") or "BLOCKED: another Claude session is working in this path.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
