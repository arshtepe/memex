"""Which files and checkouts a shell command changes, read from its text: redirections, `sed -i`, `tee`, `mv`/`cp`/`rm`,
and git commands that move HEAD, rewrite the tree or stage everything. Used by the Stop check (hooks/stop_check.py)
and the coordination add-on's guard. Conservative on purpose: what it cannot place it leaves out.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import os
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # pathkey.py, shared with the server
import pathkey  # noqa: E402

WHOLE_CHECKOUT = {"checkout", "switch", "reset", "rebase", "pull", "merge", "stash", "cherry-pick",
                  "revert", "am", "clean"}


def resolve(p: str, cwd: str) -> str:
    # pathkey.join expands variables and understands C:\x, C:/x, Git Bash /c/x and UNC. Expansion matters:
    # shlex leaves "$HOME/..." alone, and an unexpanded one resolved against the cwd, walked up to whatever
    # repo the terminal was in, and leased the wrong checkout (2026-09-10).
    return pathkey.join(cwd, p)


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
        # left $SP literal, and a scratchpad write was taken for an edit inside a repo checkout.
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
