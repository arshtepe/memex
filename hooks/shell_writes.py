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
                  "revert", "am", "clean", "restore"}
# git options before the subcommand that take the next word as their value (`git -c k=v commit`, `git --git-dir x log`)
GIT_GLOBAL_WITH_VALUE = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"}
# `git restore` options that take the next word as their value; everything else after it is a path
RESTORE_WITH_VALUE = {"-s", "--source", "--pathspec-from-file"}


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
        lex = shlex.shlex(strip_heredocs(cmd).replace("\n", " ; "), posix=True, punctuation_chars=";&|<>()")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    # shlex runs adjacent punctuation together (";(", ")>"): give each paren a token of its own. Only unquoted
    # punctuation runs are split; a quoted "(a)" is a word and stays one.
    out = []
    for t in toks:
        if t and set(t) <= set(";&|<>()") and ("(" in t or ")" in t):
            out += [p for p in re.findall(r"[()]|[^()]+", t)]
        else:
            out.append(t)
    return out


SED_NOARG, PERL_NOARG = set("nErsuz"), set("pnawsTtWXUScE")


def inplace_files(cmd0: str, words: list[str]) -> list[str] | None:
    """The files a `sed`/`perl` command edits in place, or None when it does not edit in place. Reads combined flags
    (sed -Ei, perl -pi, -i.bak) and returns every file operand: the script is the first operand unless -e/-f gave it."""
    inplace, script_given, operands, i = False, False, [], 1
    while i < len(words):
        t = words[i]
        if t == "--":
            operands += words[i + 1:]
            break
        if t.startswith("--"):
            if t.startswith("--in-place"):
                inplace = True
            elif t in ("--expression", "--file"):
                script_given = True
                i += 1                                      # its value is the next word
            elif t.startswith(("--expression=", "--file=")):
                script_given = True
            elif t == "--line-length":
                i += 1
            i += 1
            continue
        if t.startswith("-") and len(t) > 1:
            j = 1
            while j < len(t):
                c = t[j]
                if c == "i":
                    inplace = True
                    # BSD sed's suffix is its own word: `sed -i '' ...`, `sed -i .bak ...`
                    if cmd0 == "sed" and t == "-i" and i + 1 < len(words) and re.match(r"^(|\.[A-Za-z0-9_~-]+)$", words[i + 1]):
                        i += 1
                    break                                   # whatever follows in this word is the backup suffix
                if c in ("ef" if cmd0 == "sed" else "eE"):
                    script_given = True
                    if j == len(t) - 1:
                        i += 1                              # its value is the next word
                    break
                if cmd0 == "sed" and c == "l":
                    if j == len(t) - 1:
                        i += 1
                    break
                if cmd0 == "perl" and c in "0l":
                    j += 1
                    while j < len(t) and t[j] in "0123456789abcdefxABCDEF":
                        j += 1
                    continue
                if c not in (SED_NOARG if cmd0 == "sed" else PERL_NOARG):
                    break                                   # an option with an attached value (-Mmod, -I dir, ...)
                j += 1
            i += 1
            continue
        operands.append(t)
        i += 1
    if not inplace:
        return None
    files = operands if script_given else operands[1:]
    # never a sed script taken for a file name, whatever the parse above got wrong
    return [f for f in files if f and not re.match(r"^s[/|#]|^\d|^/.*/", f)]


def bash_targets(cmd: str, cwd: str) -> list[tuple[str, str, str]]:
    """[(path, op, why)] for the parts of a shell command that change something. op is
    edit (a file), branch (moves HEAD or rewrites the tree), stage_all (git add -A / commit -a) or index."""
    toks = tokenize(cmd)
    if toks is None:
        return []
    segs, cur = [], []
    for t in toks:
        if t in SEPARATORS or t in ("(", ")"):                 # a subshell is commands like any other: `(rm foo)`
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
            # global options come before the subcommand; the ones with a value take the next word (or "=value"),
            # which must not be read as the subcommand: `git -c core.pager=cat checkout main` is a checkout
            while i < len(words) and words[i].startswith("-"):
                name, eq, val = words[i].partition("=")
                if name in GIT_GLOBAL_WITH_VALUE and not eq:
                    val = words[i + 1] if i + 1 < len(words) else ""
                    i += 2
                else:
                    i += 1
                if name == "-C" and val:
                    gdir = resolve(val, gdir)                # each -C is relative to the one before
                elif name == "--work-tree" and val:
                    gdir = resolve(val, cwd)
            sub = words[i] if i < len(words) else ""
            rest = words[i + 1:]
            if sub == "restore":
                paths, j = [], 0
                while j < len(rest):
                    a = rest[j]
                    if a == "--":
                        paths += rest[j + 1:]
                        break
                    if a in RESTORE_WITH_VALUE:
                        j += 2
                        continue
                    if not a.startswith("-"):
                        paths.append(a)
                    j += 1
                if any(p in (".", ":/", "*", "./") for p in paths):
                    out.append((gdir, "branch", "git restore ."))
                else:
                    out += [(resolve(p, gdir), "edit", "git restore path") for p in paths]
            elif sub in WHOLE_CHECKOUT:
                if sub == "checkout" and "--" in rest:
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
        if cmd0 in ("sed", "perl"):
            out += [(resolve(f, cwd), "edit", f"{cmd0} -i") for f in inplace_files(cmd0, words) or []]
        if cmd0 in ("mv", "cp", "rm", "touch", "mkdir") and len(words) > 1:
            args = [t for t in words[1:] if not t.startswith("-")]
            for a in (args if cmd0 in ("rm", "touch", "mkdir") else args[-1:]):
                out.append((resolve(a, cwd), "edit", cmd0))
        if cmd0 == "tee":
            out += [(resolve(t, cwd), "edit", "tee") for t in words[1:] if not t.startswith("-")]
    # A path that still holds $VAR or `...` cannot be placed: skip it rather than guess, since a guess lands on
    # whatever repo the terminal is in and blocks or leases the wrong checkout.
    return [t for t in out if "$" not in t[0] and "`" not in t[0]]
