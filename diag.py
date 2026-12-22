"""Diagnostic log that is safe to send: what memex did, never what anyone wrote.

The full logs (logs/hooks.jsonl, logs/events.jsonl) keep previews of prompts, notes and rules, paths and account
names, so they never leave the machine. This module writes a second, reduced copy of the same records to
logs/diag/YYYY-MM-DD.<source>.jsonl, which a user can export with tools/diag_export.py and send to the maintainers
when something misbehaves.

Privacy is by allowlist, not by filtering out bad values. A field survives only if its kind is known:
  numbers and booleans     kept as they are
  LABELS                   short machine labels (decision, path, outcome, ...): kept only when they look like a label
  ERRORS                   reduced to the exception class ("TimeoutError"), never the message
  IDS                      memory ids, cut to 8 hex characters (random UUIDs, meaningless without the store)
  HASHED                   session, scope, account, device: replaced by a keyed hash ("repo#3fa1c2"); the key
                           (logs/diag/.key) stays on the machine, so the same repo gets the same tag in every line
                           but the name cannot be recovered or guessed from it
Every other field is dropped: previews, sha1s of text, paths, report tails, raw model output.

Day files older than KEEP_DAYS are deleted on write. Set MEMEX_DIAG=0 to turn the log off. Never raises.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import datetime as dt
import glob
import hashlib
import hmac
import json
import os
import re
import secrets

KEEP_DAYS = 7
VERSION = 1

LABELS = frozenset({
    "hook", "event", "decision", "source", "path", "reason", "outcome", "kind", "mode", "state", "skipped",
    "fallback", "purpose", "provider", "model", "model_name", "trigger", "category", "on_mode", "load",
    "machine_tag", "prompt_source", "capture_source", "verdict", "provenance", "outage_block", "tool", "phase",
    "scope_from", "turn_kind",
})
LABEL_LISTS = frozenset({"tags", "rules", "repeated_rules", "enforced"})
ERRORS = frozenset({"error", "selector_error", "prompt_error", "constraint_error", "context_error", "gc_error",
                    "presence_error"})
IDS = frozenset({"id", "note_id", "ids", "ids_returned", "ids_deduped", "injected_ids", "picked_raw",
                 "outage_shortlist", "fallback_dropped", "dropped_kind_ids", "feedback_followed", "feedback_missed",
                 "feedback_unknown_ids", "rule_memories", "asked", "pending", "note_ids", "near_not_refused", "own_handoff"})
HASHED = {"session": "s", "session_from": "s", "account": "acct", "device": "dev", "domain": "dom",
          "caller_index_domain": "dom"}
HEAD_ONLY = frozenset({"phase", "provenance"})  # "push:<repo>" -> "push", "verified:<source>" -> "verified"
SCOPES = frozenset({"scope", "scopes", "cross_scope", "extra_scopes", "own_handoff_scope"})
# Labels that some callers fill with their own words (a job's purpose, a job's source): only known values pass.
ENUMS = {
    "purpose": frozenset({"phase", "prompt", "recall", "warm", "index", "judge", "enrich", "review", "check"}),
    "source": frozenset({"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop",
                         "SubagentStop", "PreCompact", "SessionEnd", "Notification", "startup", "resume", "compact",
                         "clear", "auto", "manual", "hook", "mcp", "cli"}),
}

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+(\+00:00|Z)$")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.:+\-]{1,48}$")
ID_RE = re.compile(r"^[0-9a-f]{8}")
ERR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]{0,60})(?=:|$)")
SCOPE_KINDS = ("repo", "dir", "org", "global")

_key_cache: dict[str, bytes] = {}
_pruned: set[str] = set()


def enabled() -> bool:
    return os.environ.get("MEMEX_DIAG", "1") not in ("0", "false", "off", "no")


def _key(base: str) -> bytes:
    if base in _key_cache:
        return _key_cache[base]
    path = os.path.join(base, ".key")
    try:
        with open(path, "rb") as fh:
            k = fh.read().strip()
    except FileNotFoundError:
        k = secrets.token_hex(32).encode()
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(k)
        except FileExistsError:                 # another process made it first: use theirs
            with open(path, "rb") as fh:
                k = fh.read().strip()
    _key_cache[base] = k
    return k


def tag(prefix: str, value: str, key: bytes) -> str:
    return f"{prefix}#" + hmac.new(key, value.encode("utf-8", "ignore"), hashlib.sha256).hexdigest()[:8]


def _scope(value: str, key: bytes) -> str:
    kind = value.split(":", 1)[0] if ":" in value else ""
    if value == "global":
        return "global"
    return tag(kind if kind in SCOPE_KINDS else "scope", value, key)


def _label(v):
    if isinstance(v, str):
        v = v.split("(", 1)[0].strip()          # "verified (events.jsonl ...)" -> "verified"
        v = re.sub(r"\s+", "_", v)             # "no model loaded" -> "no_model_loaded"
        return v if LABEL_RE.match(v) else None
    return None


def sanitize(rec: dict, key: bytes) -> dict:
    """The diag copy of one log record. Pure: the same input always gives the same output."""
    out: dict = {}
    for k, v in rec.items():
        if v is None or v == "" or v == [] or not KEY_RE.match(str(k)):
            continue
        if k == "ts":
            if isinstance(v, str) and TS_RE.match(v):
                out[k] = v
        elif isinstance(v, bool) or (isinstance(v, (int, float)) and not isinstance(v, bool)):
            out[k] = v
        elif k in LABELS:
            lab = _label(v.split(":", 1)[0] if k in HEAD_ONLY and isinstance(v, str) else v)
            if lab and k in ENUMS and lab not in ENUMS[k]:
                lab = "other"
            if lab and k == "tool" and lab.startswith("mcp__"):
                lab = "mcp"                     # an MCP server's name can say whose it is
            if lab:
                out[k] = lab
        elif k in LABEL_LISTS and isinstance(v, list):
            labs = [x for x in (_label(i) for i in v) if x]
            if labs:
                out[k] = labs[:20]
        elif k in ERRORS and isinstance(v, str):
            m = ERR_RE.match(v.strip())
            out[k] = m.group(1) if m else "error"
        elif k in IDS:
            vals = v if isinstance(v, list) else [v]
            ids = [i[:8] for i in vals if isinstance(i, str) and ID_RE.match(i)]
            if ids:
                out[k] = ids[:50] if isinstance(v, list) else ids[0]
        elif k in HASHED and isinstance(v, str):
            out[k] = tag(HASHED[k], v[:12] if HASHED[k] == "s" else v, key)
        elif k in SCOPES:
            vals = v if isinstance(v, list) else str(v).split(",")
            tags = [_scope(s.strip(), key) for s in vals if isinstance(s, str) and s.strip()]
            if tags:
                out[k] = tags[:20]
    return out


def check(rec: dict) -> list[str]:
    """Why a diag line is not safe to send ([] when it is). The exporter runs this on every line."""
    bad = []
    for k, v in rec.items():
        if not KEY_RE.match(str(k)):
            bad.append("a field name that is not a plain identifier")
            continue
        if k == "ts":
            if not (isinstance(v, str) and TS_RE.match(v)):
                bad.append("ts: not a timestamp")
            continue
        if k == "src":
            if v not in ("hooks", "server"):
                bad.append("src: unknown source")
            continue
        vals = v if isinstance(v, list) else [v]
        for x in vals:
            if isinstance(x, (bool, int, float)):
                continue
            if not isinstance(x, str):
                bad.append(f"{k}: not a scalar")
            elif k in IDS and not re.match(r"^[0-9a-f]{8}$", x):
                bad.append(f"{k}: not an id")
            elif (k in HASHED or k in SCOPES) and not re.match(r"^([a-z]+#[0-9a-f]{8}|global)$", x):
                bad.append(f"{k}: not a hashed tag")
            elif k in ERRORS and not ERR_RE.match(x):
                bad.append(f"{k}: not an error class")
            elif k in LABELS or k in LABEL_LISTS:
                if not LABEL_RE.match(x):
                    bad.append(f"{k}: not a label")
                elif k in ENUMS and x not in ENUMS[k] | {"other"}:
                    bad.append(f"{k}: not a known value")
            elif k not in IDS | ERRORS | set(HASHED) | SCOPES:
                bad.append(f"{k}: field not allowed")
    return bad


def _prune(base: str, today: str) -> None:
    if today in _pruned:
        return
    _pruned.add(today)
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=KEEP_DAYS)).isoformat()
    for p in glob.glob(os.path.join(base, "????-??-??.*.jsonl")):
        if os.path.basename(p)[:10] < cutoff:
            try:
                os.remove(p)
            except OSError:
                pass


def record(source: str, log_dir: str, rec: dict) -> None:
    """Write the diag copy of `rec` (a hooks.jsonl or events.jsonl record) under log_dir/diag/."""
    if not enabled():
        return
    try:
        base = os.environ.get("MEMEX_DIAG_DIR") or os.path.join(log_dir, "diag")
        os.makedirs(base, mode=0o700, exist_ok=True)
        line = {"v": VERSION, "src": source, **sanitize(rec, _key(base))}
        today = (line.get("ts") or dt.datetime.now(dt.timezone.utc).isoformat())[:10]
        path = os.path.join(base, f"{today}.{source}.jsonl")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, separators=(",", ":")) + "\n")
        _prune(base, today)
    except Exception:  # noqa: BLE001  a diag failure must never break a hook or a request
        pass
