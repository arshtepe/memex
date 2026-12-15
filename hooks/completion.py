"""Required steps a finished turn skipped, judged from the tool calls alone (no model).

Each rule comes from stored memories and fires only while one of them is active (live) or existed at the time
(replay), so retiring the memory retires the rule. Rules read compact action lines ("Bash: <command>",
"Edit: <path>", "<tool>: <json>"), the same form the offline replay uses, so both judge identically.

Measured 2026-09-14 on the 10 sessions with the most corrections: these were the only leak-free catches of later
user corrections (asking before read-only GCP, a PR opened and not watched, service edits left uncommitted).

Which memories each rule hangs on, the repo whose delivery flow it checks and the messages are the user's own:
config/completion-rules.json (gitignored; LESSONS_COMPLETION_RULES overrides the path), shaped like
config/completion-rules.example.json. Without that file every rule is off: no rule has a source memory.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re

RULES_FILE = os.environ.get("LESSONS_COMPLETION_RULES") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "completion-rules.json")
NEVER = re.compile(r"(?!x)x")

PUSH = re.compile(r"^Bash: .*\bgit(?:\s+-[Cc]\s+\S+)*\s+push\b")
PR_CREATE = re.compile(r"^Bash: .*\bgh pr create\b")
# a call to a locally running service; config `live_call` adds a project's own forms (a smoke-test script, a CLI)
LIVE_CALL_BASE = r"curl .*(localhost|127\.0\.0\.1)"
LIVE_CALL = re.compile(LIVE_CALL_BASE, re.I)
GREPTILE_TRIGGER = re.compile(r"@greptileai", re.I)
PR_WATCH = re.compile(r"^(Monitor: |Bash: .*(gh pr checks|check-runs|gh pr view .*(reviews|comments|body)|greptile))", re.I)
READY_CLAIM = re.compile(r"(ready (?:for|to) (?:review|merge)|greptile(?:'s)? (?:is )?(?:clean|5/5)|confidence score (?:is )?5/5|"
                         r"all checks (?:pass|green))", re.I)
ASK_RO_GCP = re.compile(r"(ok to run|should i run|want me to run|shall i run|run it\?|may i run|okay to run)", re.I)
RO_GCP = re.compile(r"(gcloud logging read|bq query|gcloud storage (ls|cat|describe)|cloudtrace)", re.I)
LINEAR_URL = re.compile(r"linear\.app/")
COMMIT = re.compile(r"^Bash: .*\bgit(?:\s+-[Cc]\s+\S+)*\s+commit\b")
IMPLEMENT = re.compile(r"\b(fix|implement|ticket|feature|add|change|refactor|pr)\b", re.I)
# the person said this work stops short of a PR ("no PR", "don't push", "just locally", "investigate only")
NO_PR_WANTED = re.compile(r"(\b(no|don'?t|do not|without|never)\b[^.\n]{0,25}\b(pr|pull request|push)\b|"
                          r"\bjust (locally|local|the code|a draft)\b|\b(only|just) (investigate|analy[sz]e|explore)\b)", re.I)
PENDING_GREPTILE = re.compile(r"(still running|re-?triggered|re-?review (?:is )?(?:requested|running|pending)|waiting (?:for|on) greptile|"
                              r"\b[1-4]/5\b|not (?:yet )?5/5|will (?:wait|watch|report)|once greptile)", re.I)

# rule code -> what the block tells the session unless the config file gives its own message
MESSAGES = {
    "H1": "You pushed or opened a PR after editing a service, with no local API run after the last edit. Boot the "
          "service and drive the real API for this round of changes, or say plainly why it cannot run locally.",
    "H2": "You pushed to a branch of this repo and did not re-trigger Greptile. Comment @greptileai on the PR and "
          "confirm the new check-run started after the comment.",
    "H3": "You opened a PR and ended the turn without watching its checks or Greptile score. Start a watch on the PR's "
          "checks and score before finishing.",
    "H4": "Your report says the PR is ready or clean, but nothing this turn read its checks or Greptile score. Read "
          "them before claiming it.",
    "H5": "You are asking permission for a read-only GCP query. Read-only gcloud/bq queries run without asking: run it.",
    "H6": "The task links a Linear ticket that was never read. Read it (Linear MCP) before concluding.",
    "H7": "You changed services in an implementation task and ended with nothing committed and no reason given. "
          "Follow the repo's feature delivery flow or say why it stops here.",
    "H9": "You changed services for an implementation task and are finishing with nothing pushed and no PR. \"Fix it\" "
          "means deliver: follow the repo's feature delivery flow to a green PR. Opening the PR needs no further "
          "go-ahead. If this task should stop before a PR, say why in one line.",
}
RULES: dict = {}          # rule code -> (source memories, message); set by configure()
REPO_MARK = ""            # path fragment of the repo whose delivery flow H2, H3, H7 and H9 check ("" = none)
SERVICE_EDIT = NEVER      # an edit under the repo's services (H1, H7, H9)
LINEAR_READ = re.compile(r"mcp__[^:]*linear", re.I)


def load(path: str = RULES_FILE) -> dict:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def configure(cfg: dict) -> None:
    """Apply a rules config: {"repo": "/monorepo", "service_path": "/monorepo/services/", "ticket_read": <regex>,
    "live_call": <regex>, "rules": {"H1": {"memories": [...], "message": "..."}, ...}}. A rule with no memories never
    fires."""
    global REPO_MARK, SERVICE_EDIT, LINEAR_READ, LIVE_CALL
    REPO_MARK = (cfg.get("repo") or "").rstrip("/")
    svc = cfg.get("service_path") or ""
    SERVICE_EDIT = re.compile(r"^(Edit|Write|MultiEdit): .*" + re.escape(svc)) if svc else NEVER
    try:
        LINEAR_READ = re.compile(cfg.get("ticket_read") or r"mcp__[^:]*linear", re.I)
    except re.error:
        LINEAR_READ = re.compile(r"mcp__[^:]*linear", re.I)
    extra = cfg.get("live_call") or ""
    try:
        LIVE_CALL = re.compile(f"({LIVE_CALL_BASE})|({extra})" if extra else LIVE_CALL_BASE, re.I)
    except re.error:
        LIVE_CALL = re.compile(LIVE_CALL_BASE, re.I)
    given = cfg.get("rules") or {}
    RULES.clear()
    for code, msg in MESSAGES.items():
        r = given.get(code) or {}
        RULES[code] = (list(r.get("memories") or []), r.get("message") or msg)


configure(load())


def compact(block: dict) -> str:
    name, inp = block.get("name", "?"), block.get("input") or {}
    if name == "Bash":
        # 2000, not 220: a commit after a long `git add` path list was cut off and read as "nothing committed" (H7)
        return "Bash: " + " ".join((inp.get("command") or "").split())[:2000]
    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Read"):
        return f"{name}: {inp.get('file_path') or inp.get('notebook_path') or ''}"
    return f"{name}: " + json.dumps(inp, ensure_ascii=False)[:180]


def check(turn_actions: list[str], session_actions: list[str], report: str, ask: str, cwd: str,
          active, asks: list[str] | None = None) -> list[dict]:
    """[{rule, memories, message}] for the required steps this finished turn skipped. `active(ids) -> list` returns
    which of the source memories count (active now, or existed at the time in a replay). `asks`: every message the
    person typed this session, oldest first (defaults to this turn's ask)."""
    asks = asks if asks is not None else [ask]
    acts = turn_actions
    in_repo = bool(REPO_MARK) and (REPO_MARK in (cwd or "") or any(REPO_MARK + "/" in a for a in acts))
    hits = []

    def hit(code: str, why: str) -> None:
        src = active(RULES[code][0]) if RULES[code][0] else []
        if src:
            hits.append({"rule": code, "memories": src, "why": why, "message": RULES[code][1]})

    start = len(session_actions) - len(acts)
    for k, a in enumerate(acts):
        if PUSH.search(a) or PR_CREATE.search(a):
            before = session_actions[:start + k]
            last_edit = max((j for j, b in enumerate(before) if SERVICE_EDIT.search(b)), default=None)
            if last_edit is not None and not any(LIVE_CALL.search(b) for b in before[last_edit:]):
                hit("H1", "push or PR after a service edit with no local API call since")
            break
    pushes = [k for k, a in enumerate(acts) if PUSH.search(a)]
    if in_repo and pushes and not any(GREPTILE_TRIGGER.search(a) for a in acts[pushes[-1]:]) \
            and not any(PR_CREATE.search(a) for a in acts):
        hit("H2", "push with no @greptileai after it")
    prs = [k for k, a in enumerate(acts) if PR_CREATE.search(a)]
    if in_repo and prs and not any(PR_WATCH.search(a) for a in acts[prs[-1]:]):
        hit("H3", "gh pr create with no watch of checks afterwards")
    m = READY_CLAIM.search(report or "")
    if m and not any(PR_WATCH.search(a) for a in acts):
        hit("H4", f"report says '{m.group(0)}' with no checks read this turn")
    if ASK_RO_GCP.search((report or "")[-600:]) and RO_GCP.search(report or ""):
        hit("H5", "report asks before a read-only GCP query")
    if LINEAR_URL.search(ask or "") and not any(LINEAR_READ.search(a) for a in session_actions):
        hit("H6", "Linear ticket linked, never read")
    if in_repo and IMPLEMENT.search(ask or "") and any(SERVICE_EDIT.search(a) for a in acts) \
            and not any(COMMIT.search(a) for a in acts) \
            and not re.search(r"\b(not committed|uncommitted|didn't commit|did not commit|left unstaged|no commit)\b", report or "", re.I):
        hit("H7", "service edits this turn, no commit, no reason given")
    # 2026-09-15: "fix it", then code, tests and a local API run, then "say the word and I'll open
    # the PR"; the delivery skill named at its first edit was never loaded. H7 only sees a missing commit.
    if in_repo and any(SERVICE_EDIT.search(a) for a in session_actions) \
            and any(SERVICE_EDIT.search(a) or COMMIT.search(a) for a in acts) \
            and any(IMPLEMENT.search(x or "") for x in asks) \
            and not any(PUSH.search(a) or PR_CREATE.search(a) for a in session_actions) \
            and not any(NO_PR_WANTED.search(x or "") for x in asks):
        hit("H9", "service edits this session, implementation ask, nothing pushed and no PR")
    # H8 retired 2026-09-18. It required the turn to have re-triggered Greptile or armed a watch AND to have said so,
    # which made it fire on the sessions doing the right thing and reporting it honestly: 10 of the 16 shadow blocks
    # on 2026-09-17, and the rule the 16-day replay judged wrong in 41 of 48 firings. What was actually missing is
    # reading the score (the check passes at 4/5), and that belongs where the score is read, not at the stop.
    return hits


def infer_feedback(delivered: list[str], hits: list[dict], turn_actions: list[str], active=None) -> dict:
    """Feedback the stop gate can state without asking: a delivered memory behind a fired rule was missed; one behind
    a rule whose moment happened this turn and did not fire was followed. The rest stay unknown. `active` maps a
    rule's cited ids to the live ones, as in check(), so a reworded memory is still matched."""
    active = active or (lambda ids: list(ids))
    fired = {m for h in hits for m in h["memories"]}
    moments = {
        "H1": any(PUSH.search(a) or PR_CREATE.search(a) for a in turn_actions),
        "H2": any(PUSH.search(a) for a in turn_actions),
        "H3": any(PR_CREATE.search(a) for a in turn_actions),
        "H7": any(SERVICE_EDIT.search(a) for a in turn_actions),
        "H9": any(SERVICE_EDIT.search(a) for a in turn_actions),
    }
    followed = {m for code, happened in moments.items() if happened and RULES[code][0]
                for m in active(RULES[code][0])} - fired
    out = {"missed": [], "followed": [], "unknown": []}
    for i in delivered:
        out["missed" if i in fired else "followed" if i in followed else "unknown"].append(i)
    return out
