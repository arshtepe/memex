"""When a session's work moves into a new phase, or a command fails, memory is looked up again (phase_recall.py).

Why (2026-09-14 analysis): memory is selected once per prompt from the prompt text, then a session works alone for
dozens of tool calls. It pushes, opens a PR, deploys or queries prod without the rules for that moment being
looked up, and lessons_recall mid-task happened about 5 times per 100 prompts. Rules the start block did carry were
still broken at the moment they applied.

Pure functions, shared by the live hook and the offline replay, so both judge the same way.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import re

FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

# (phase, pattern, what the session is about to do) — first match wins; patterns run on the normalized command
BASH_PHASES = [
    ("deploy", re.compile(r"(development_tag\.sh|production_tag\.sh|\bdeploy\.sh\b|gcloud\s+run\s+deploy|terraform\s+apply|"
                          r"kubectl\s+apply|firebase\s+deploy|eas\s+(build|submit)|fastlane\b|xcodebuild\b.*\barchive\b)", re.I),
     "deploy or release"),
    ("pr-create", re.compile(r"\bgh\s+pr\s+create\b", re.I), "open a pull request"),
    ("pr-update", re.compile(r"\bgh\s+pr\s+(comment|review|merge|ready|edit)\b|\bgh\s+api\s+\S*pulls/\d+", re.I),
     "update, review or merge a pull request"),
    ("push", re.compile(r"\bgit\s+push\b", re.I), "push commits"),
    ("commit", re.compile(r"\bgit\s+commit\b", re.I), "commit changes"),
    ("db", re.compile(r"\bpsql\b|cloud-sql-proxy|\bgcloud\s+sql\b", re.I), "query or change a database"),
    ("gcp", re.compile(r"\b(gcloud|bq|gsutil)\b", re.I), "run a GCP command"),
    ("secrets", re.compile(r"secrets\s+versions\s+access|\.env\b.*\b(cat|grep)\b|\b(cat|grep)\b.*\.env\b", re.I),
     "read a secret or .env value"),
    ("external-api", re.compile(r"\bcurl\b.*https?://(?!localhost|127\.0\.0\.1|0\.0\.0\.0)", re.I), "call an external API"),
    ("local-server", re.compile(r"\b(pnpm|npm|yarn)\s+(run\s+)?(start|dev)\b|\bnest\s+start\b|docker\s+compose\s+up", re.I),
     "start a local server"),
    ("tests", re.compile(r"\b(pnpm|npm|yarn)\s+(run\s+)?(test|eval\S*)\b|\bpytest\b|\btests/run\.sh\b|\bvitest\b", re.I),
     "run tests or evals"),
]
GIT_C = re.compile(r"\bgit\s+-C\s+(\"[^\"]*\"|'[^']*'|\S+)\s+")
READONLY_START = re.compile(r"^\s*(grep|rg|cat|head|tail|ls|echo|sed\s+-n|wc|jq|find)\b")


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def strip_heredocs(cmd: str) -> str:
    """Heredoc bodies are data: a CLAUDE.md text mentioning psql read as a database phase in the 2026-09-14 replay."""
    out, lines, i = [], cmd.split("\n"), 0
    while i < len(lines):
        out.append(lines[i])
        delims = [m.group(2) for m in HEREDOC.finditer(lines[i])]
        i += 1
        for d in delims:
            while i < len(lines) and lines[i].strip() != d:
                i += 1
            i += 1
    return "\n".join(out)


def normalize(cmd: str) -> str:
    """`git -C path push` reads as `git push` (a regex on `git push` missed it on 2026-09-14); heredoc bodies dropped."""
    return GIT_C.sub("git ", strip_heredocs(cmd or ""))


def detect(tool: str, inp: dict, repo: str = "") -> tuple[str, str] | None:
    """(phase key, description) for a tool call that starts a phase, or None. The key includes the repo, so each
    phase is looked up once per repo per session."""
    if tool in FILE_TOOLS:
        return (f"edit:{repo or '?'}", f"start editing code in {repo or 'a folder'}")
    if tool != "Bash":
        return None
    cmd = normalize(inp.get("command") or "")
    if READONLY_START.match(cmd) and not re.search(r"\b(git|gh|gcloud|bq|curl|psql)\b", cmd):
        return None
    for name, pat, desc in BASH_PHASES:
        if pat.search(cmd):
            return (f"{name}:{repo or '?'}", desc)
    return None


ERROR = re.compile(r"(\berror\b|\bfatal\b|exception|traceback|not found|permission denied|access denied|refused|"
                   r"\bfailed\b|unauthorized|forbidden|\b(401|403|404|500|502|503)\b|no such file|command not found|"
                   r"cannot |could not |timed out|ECONN|must be set|invalid)", re.I)
# not failures of the work: our own hooks stopping a call, a person or the permission classifier declining it
NOT_A_FAILURE = re.compile(r"(hook error|<tool_use_error>|doesn't want to proceed|was rejected|denied by the Claude Code|"
                           r"Memory for what you|BLOCKED: another Claude session|auto mode cannot determine)", re.I)
# exploration: a missing path while looking around, or a shell glob with no match, is not a problem with the work
EXPLORE_ONLY = re.compile(r"^\s*(ls|cat|head|tail|sed\s+-n|grep|rg|find|wc|jq|echo|awk|stat|file|tree|diff|sort|uniq|cut|tr|xargs|"
                          r"printf|env|test|which|type|sed|\[|git\s+(show|log|diff|status|rev-parse|grep|ls-files|blame|cat-file|branch|remote))\b")
SHELL_NOISE = re.compile(r"(no matches found|\(eval\):\d+: =+ not found|: =+: command not found)")
# a script written inline for analysis: its traceback is the session's own scratch code, not the system under work
INLINE_SCRIPT = re.compile(r"(\bpython3?\s+(-c\b|-\s*<<)|\bnode\s+-e\b|<<-?\s*['\"]?[A-Z]+['\"]?)")
EXIT = re.compile(r"^Exit code (\d+)")


def failure(tool_response, is_error: bool = False, command: str = "") -> str | None:
    """The line saying a command failed, or None. Only a command that actually failed counts (non-zero exit, or the
    tool marked it an error): searching logs full of "error" is not a failure, and on 2026-09-14 a first version that
    read words in the output fired on 140 of 545 calls of one investigation session."""
    if isinstance(tool_response, dict):
        text = "\n".join(str(tool_response.get(k) or "") for k in ("stderr", "stdout", "error"))
        code = next((tool_response.get(k) for k in ("exit_code", "exitCode", "returncode") if tool_response.get(k) is not None), None)
        is_error = is_error or bool(tool_response.get("is_error")) or (code is not None and str(code) != "0")
    else:
        text = str(tool_response or "")
    m = EXIT.match(text.strip())
    if m:
        is_error = is_error or m.group(1) != "0"
    if not is_error or NOT_A_FAILURE.search(text[:400]) or INLINE_SCRIPT.search(command or ""):
        return None
    # the exit status of a list or pipeline is its last command's: `build && grep x` failing is grep finding nothing
    segments = [seg for seg in re.split(r"&&|\|\||;|\||\n", strip_heredocs(normalize(command or ""))) if seg.strip() and not re.match(r"^\s*(cd|done|fi|then|else)\b", seg)]
    if segments and EXPLORE_ONLY.match(re.sub(r"^\s*\S+=\S+\s+", "", segments[-1])):
        return None
    lines = [l for l in text.strip().splitlines() if l.strip() and not EXIT.match(l.strip()) and not SHELL_NOISE.search(l)]
    for line in lines[-12:][::-1]:
        if ERROR.search(line):
            return " ".join(line.split())[:240]
    return " ".join(lines[-1].split())[:240] if lines else None


def signature(line: str) -> str:
    """The same failure seen twice (retries, different ids or numbers) is looked up once."""
    core = re.sub(r"[0-9a-f]{8,}|\d+", "#", line.lower())
    return hashlib.sha1(core.encode()).hexdigest()[:12]


def situation(ask: str, what: str, detail: str) -> str:
    """The text the selector reads: what the user asked, and the moment the session is at."""
    ask = " ".join((ask or "").split())[:600]
    return f"While working on: {ask}\nNow the session is about to {what}: {' '.join(detail.split())[:400]}"


def failure_situation(ask: str, cmd: str, line: str) -> str:
    ask = " ".join((ask or "").split())[:600]
    return f"While working on: {ask}\nA command failed: {' '.join(cmd.split())[:300]}\nError: {line}"
