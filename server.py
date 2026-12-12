"""Lessons MCP server backed by mem0 (Qdrant + Ollama embeddings), all local.

A memory is a situation -> content pair carrying its kind, scope, provenance, evidence, a confidence
score, usage counters, verification timestamps and, for short-term notes, an expiry. mem0 handles
storage and semantic recall (infer=False, so text is stored verbatim); the evolution logic
(confidence, retirement, supersession, staleness, expiry, approval) lives here in metadata.

Scopes are layered: global < org:<name> < repo:<name>. A session passes the scopes it is in
(e.g. "repo:mobile-app,org:wywallet") and sees only memories at those levels plus global.

Provenance is first class. A memory says whether it was verified against a source, merely observed,
or inferred, because a past session's inference presented as fact is the failure this store exists
to stop repeating.

Everything served back is framed as guidance from the past, not the current state of the world.
"""
import asyncio
import datetime as dt
import threading
import time
import functools
import hashlib
import json
import logging
import os
import contextvars
import re
import uuid

from mcp.server import MCPServer
from mem0 import Memory
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("lessons")

USER = os.environ.get("LESSONS_USER", "me")
LAN_PORT = int(os.environ.get("LESSONS_LAN_PORT", "8766"))
SYNC_PORT = int(os.environ.get("LESSONS_SYNC_PORT", "8767"))  # server-to-server sync, HTTPS, signed requests only     # token required here (auth.py); 8765 stays loopback-only
LOCAL_DEVICE = os.environ.get("LESSONS_DEVICE_NAME", "this-mac")
COLLECTION = os.environ.get("LESSONS_COLLECTION", "lessons")   # the test server uses its own
PORT = int(os.environ.get("PORT", "8765"))
EMBED_DIMS = int(os.environ.get("EMBED_DIMS", "768"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")

CONFIG = {
    "version": "v1.1",
    "vector_store": {
        "provider": "qdrant",
        "config": {
            "host": os.environ.get("QDRANT_HOST", "qdrant"),
            "port": int(os.environ.get("QDRANT_PORT", "6333")),
            "api_key": os.environ.get("QDRANT_API_KEY") or None,      # Qdrant requires it (tools/qdrant_key.py)
            "https": False,                                          # inside the compose network; the key alone
            "collection_name": COLLECTION,
            "embedding_model_dims": EMBED_DIMS,
        },
    },
    "embedder": {
        "provider": "ollama",
        "config": {
            "model": os.environ.get("EMBED_MODEL", "nomic-embed-text"),
            "embedding_dims": EMBED_DIMS,
            "ollama_base_url": OLLAMA_URL,
        },
    },
    # Only used by mem0 when infer=True; memories are stored verbatim, so this model is never pulled or called.
    "llm": {
        "provider": "ollama",
        "config": {"model": os.environ.get("LLM_MODEL", "qwen2.5:0.5b"), "ollama_base_url": OLLAMA_URL},
    },
    "history_db_path": os.environ.get("HISTORY_DB", "/data/history.db"),
}

_real_memory = Memory.from_config(CONFIG)
log.info("mem0 ready (user=%s, dims=%d)", USER, EMBED_DIMS)
import memory_sync  # noqa: E402

memory = memory_sync.SyncedMemory(_real_memory, on_write=lambda **kw: store_changed(**kw))   # writes also recorded for sync

# ---- taxonomy ---------------------------------------------------------------
# kind -> (label for the stored text, injected at session start?, cap per session start)
KINDS = {
    "note":       ("NOTE",  True,   5),   # short-term: constraints, decisions, artifacts, next; expires
    # Preferences are standing instructions: a cap here silently drops rules Artem gave me, and they all
    # sit at the same confidence so the choice would be arbitrary. Effectively uncapped; if this passes
    # ~30, consolidate with lessons_review rather than letting the cap decide.
    "preference": ("DO",    True,  40),   # how the user wants me to work
    "lesson":     ("DO",    True,  14),   # a correction to how I work; must hold outside the repo it came from
    # A finding is knowledge about how a system behaves, learned by investigation. It is durable, but it
    # only means anything inside the code it describes, so it is never injected: the model pulls it with
    # lessons_recall when the task touches that code. Uncapped, because nothing uncapped is being paid for.
    "finding":    ("FOUND", False,  0),   # how a system actually behaves; recall only
    "fact":       ("FACT",  True,  12),   # environment / project truth at the time it was written
    "procedure":  ("STEPS", False,  0),   # a sequence that worked and is non-obvious; recall only
    "reference":  ("REF",   False,  0),   # pointer to a skill, path or URL; recall only
}
INJECT_ORDER = ("note", "preference", "lesson", "fact")
NOTE_TTL_DAYS = 3
PROVENANCE = ("verified", "observed", "inferred")   # verified may carry ":<source>"

# ---- category: work, project or personal (Artem, 2026-09-15) -----------------------------------------------------
# work: any occupation or client work, in any field (a lawyer's filing rule is work), and how the user wants the
# assistant to work. project: side projects and hobby builds, still "how to do something". personal: the user's
# private life (family, health, own money, home and whereabouts, beliefs, feelings, tastes unrelated to work).
# Personal memories are saved only when LESSONS_PERSONAL_MEMORIES is on, which setup asks about and which is off by
# default; while it is off nothing personal is written, received from a syncing peer, or shown, even if some was
# stored earlier. Credentials, identity documents and special categories (health, religion, politics, sexuality) are
# never stored whatever the switch says.
CATEGORIES = ("work", "project", "personal")
PERSONAL_ENABLED = os.environ.get("LESSONS_PERSONAL_MEMORIES", "false").strip().lower() in ("1", "true", "yes", "on")
PERSONAL_OFF = ("Not saved: personal memories are turned off on this server (LESSONS_PERSONAL_MEMORIES). Nothing "
                "personal is stored. If the memory has a work or project part, record only that part, without the "
                "personal detail.")

# ---- evolution rules ---------------------------------------------------------
START_CONF = 0.50
DELTA = {"helped": +0.15, "confirmed": +0.10, "contradicted": -0.30, "noise": -0.20,
         # delivered but never acted on: says the selector picked it for the wrong task, nothing about the memory
         "not_used": 0.0}
RETIRE_BELOW = 0.15
INJECT_MIN_CONF = 0.30
STALE_DAYS = 120           # never recalled for this long -> review candidate
UNVERIFIED_WARN_DAYS = 30  # facts not confirmed for this long get flagged in output
# How a memory ages. Measured 2026-09-16 on 50 memories, blind-labelled first: this four-way split beats guessing
# from the kind alone (22/25 against 16/25 on memories the rubric had never seen). The test that decides the hard
# cases is the counterfactual, not whether a file is named: see AGES_RUBRIC.
AGES = ("durable", "source-bound", "snapshot", "historical")
AGES_BY_KIND = {"fact": "snapshot", "finding": "source-bound", "procedure": "source-bound", "reference": "source-bound",
                "lesson": "durable", "preference": "durable", "note": "snapshot"}
# days after the last confirmation before a memory of this class is treated as unconfirmed (0 = never)
RECHECK_DAYS = {"snapshot": float(os.environ.get("LESSONS_RECHECK_SNAPSHOT", "14")),
                "source-bound": float(os.environ.get("LESSONS_RECHECK_SOURCE", "45")),
                "durable": 0.0, "historical": 0.0}
AGES_RUBRIC = """How this memory ages (`ages`), decided by one question: what would have to change in the world for this
advice to become WRONG?
  durable       only you changing your mind, or a general engineering truth changing. Working practices, conventions,
                review habits, standing permissions, ways of testing or proving something.
  source-bound  a specific file, function, config, schema, API or tool version changing would make the ADVICE wrong.
                Third-party tools and vendor APIs count: their behaviour is someone else's code.
  snapshot      a statement about a moment that goes out of date with nobody touching any code: something in progress,
                not created or not enabled yet, what is installed or running right now.
  historical    a measurement or experiment result tied to a date. It cannot become false, only less relevant.
Naming a file, path, command or tool does NOT make a memory source-bound. Apply the counterfactual literally: if that
thing changed tomorrow, would the advice be wrong, or merely described in different words?
  - a rule that says where it is enforced ("the pre-commit hook blocks it") is durable
  - a rule naming an example target ("run the suite for the area you touched, e.g. tests/api") is durable
  - a memory about what you SHOULD DO is durable even when it names the command to run; only a memory about what
    something DOES is source-bound
  - what a named function, endpoint or flag does, or anything tied to version numbers, is source-bound
  - a pending step ("not deployed yet", "the token was never created") is a snapshot
  - a number from a run on a date is historical
  - a memory mixing a rule with the mechanism behind it takes the class of the RULE, which is what a session acts on
`breaks_when` is that answer in a few words ("if Greptile re-runs itself on push", "nothing, it happened")."""
# The goal of this gate is narrow: never refuse two DIFFERENT lessons as one. Calibrated 2026-09-19 against the
# two populations that actually meet it, both scored with the vectors production stores (nomic through Ollama):
#   every pair of distinct active memories in the SAME scope (15 pairs score >= 0.85; the highest is 0.901,
#     two face-gen findings; none reaches 0.92)
#   every refusal the gate ever made that turned out useful, i.e. the writer merged instead of storing a copy
#     (from logs/events.jsonl, 2026-09-10 to 09-19: 0.949, 0.963, 0.971, 0.978, all same scope)
# 0.94 sits between them with margin on both sides: no distinct lesson in the store is refused, and every
# refusal that was ever worth making still is. The five same-scope refusals that were wrong scored 0.79-0.87,
# and the one high-scoring wrong refusal (0.923, "do not design for backward compatibility here" against the
# global "keep APIs backward compatible") crossed scopes, which do_record no longer refuses at any score.
# Anything from NEAR_SCORE up that is not refused comes back to the writer as `near`, so a merge is never lost,
# only offered. Supersede pairs are NOT the population to calibrate on: they go through lesson_supersede and
# never meet this gate. Re-measure both populations above if the embedder changes; this is a property of its
# score scale, not a constant.
DUPLICATE_SCORE = 0.94
# Close enough to tell the writer about, not close enough to refuse over. Every refusal in the log below 0.90
# was forced through unchanged, so blocking there only cost turns; but a near-match is still worth naming,
# because on 2026-09-11 a writer handed a cross-scope match at 0.911 folded the two memories together instead
# of storing a second copy. So: refuse from DUPLICATE_SCORE in the same scope, hint from NEAR_SCORE anywhere.
# 0.80, not 0.85: replayed 2026-09-28 over 30 real saves, 10 of 74 near matches needed changing after the save and
# 4 of those scored 0.801-0.837 (among them the old "read images yourself" QC rules a tools-only rule contradicted).
# The writer is shown each one in full (lesson_record), which costs about 800 tokens on a save that has any.
NEAR_SCORE = 0.80
RECALL_MIN_SCORE = 0.55    # nomic-embed-text: real matches 0.62-0.80; unrelated text reaches 0.55-0.60
RECALL_MAX_GAP = 0.10      # also drop hits more than this far below the best hit
# The prompt path, while the selector cannot answer, delivers every close match rather than a fixed three: all hits
# within PROMPT_FALLBACK_GAP of the best, up to PROMPT_FALLBACK_MAX. Swept 2026-09-24 over floor x gap x cap on the 49
# curated eval cases and 232 logged selector prompts (scratchpad thresh_sim.py): today's 0.55/0.10/3 found 29/41 and
# 85/377 at 2.3-2.6 items a prompt; 0.55/0.07/5 found 30/41 and 102/377 at 2.8-3.9. No cap at all is not an option:
# nomic scores are bunched, so "within 0.10 of the best" was 12.6-21.3 items a prompt at 3-13% useful. Cap 8 added
# more (32/41, 121/377) at 3.7-5.8 items with the useful share down to a third.
PROMPT_FALLBACK_GAP = 0.07
PROMPT_FALLBACK_MAX = 5
# The floor on the prompt path. It only ever applies while the selector cannot answer (when it can, cosine never
# runs there), so this is the one number that decides whether memory works at all without the model. It was 0.68,
# calibrated on 2026-09-11 against 49 eval cases with the scope filter still in place, and in the six days to
# 2026-09-19 the outage fallback injected something on 6% of 545 prompts: memory effectively switched off whenever
# LM Studio unloaded the model. Replayed on 472 real prompts with the store's own vectors, no scope filter (live
# since 2026-09-19 15:02 UTC):
#   floor 0.68 -> 42% of prompts get a memory, the right one on 24%, 41% of injected items are the labelled gold
#   floor 0.55 -> 94% of prompts get a memory, the right one on 41%, 20% of injected items are the labelled gold
# The precision drop is smaller than it reads: judges found about half of the non-gold items in a cosine top-3 are
# still genuinely useful, which puts real usefulness near 60% per item, the same as the selector's 58% helped rate.
# Cost: ~2.8 items, ~900 tokens per outage prompt. 0.55 is RECALL_MIN_SCORE, already the floor lessons_recall
# uses, so the two paths now agree. The shortlist (prompt_outage_block) stays as well, but it is not a fallback on
# its own: sessions act on it ~8% of the time (543 shown, 81 followed by a fetch of a listed id, 36 of those
# coincidental).
STRICT_MIN_SCORE = RECALL_MIN_SCORE

# ---- garbage collection ------------------------------------------------------
# A stale memory is worse than no memory: it is confidently wrong about a world that moved on.
# Nothing is deleted the moment it goes quiet; everything gets a window to be confirmed or rescued.
NOTE_GRACE_DAYS = 3        # an expired note is deleted this long after its expiry
PURGE_AFTER_DAYS = 30      # retired / superseded / rejected records are deleted this long after
FACT_STALE_DAYS = 60       # a fact nobody has confirmed for this long stops being served
FACT_RETIRE_DAYS = 90      # ... and is retired here, then purged by the rule above
NEVER_RECALLED_DAYS = 120  # a lesson/finding/fact/reference never recalled since written

# Where a memory and what Artem asks right now disagree, his message wins. Replayed 2026-09-28: with the old
# "test on the PR preview instead of dev" rule in context, "deploy to dev and test it" still went to the preview in
# 4 of 4 runs without this line and to dev in 4 of 4 with it; 10 other conflict and control cases did not change.
PRECEDENCE = ("What Artem asks in his current message beats any memory: where the two conflict, do what he asked. "
              "Memories still cover everything his message does not address.")

GUIDANCE = (PRECEDENCE + "\n"
            "These are memories from past sessions, not the current state of the world. Treat them as "
            "guidance: things may have changed since they were written. A memory marked `inferred` was "
            "never checked against a source, so re-check it before acting on it.\n"
            "NEVER take the environment from a memory. Which project, environment, branch, checkout, "
            "account, key, database, flag state or version you are in is a fact about right now: run the "
            "CHECK line (or the equivalent command) and read the answer before you act or claim anything "
            "that depends on it. A memory can tell you what to check and what it was last time; it cannot "
            "tell you what is true now.\n"
            "Then report with lesson_feedback: confirmed, helped, contradicted, noise or not_used, passing your session id as `session`.")

FIELDS = ("kind", "scope", "tags", "trigger", "rule", "evidence", "verify", "provenance", "wrong_prior",
          "confidence", "times_recalled", "times_helped", "times_contradicted", "status", "superseded_by",
          "created_at", "last_verified_at", "expires_at", "updated_at",
          "judged", "judge_helped", "judge_noise", "judge_contradicted", "needs_review", "pinned",
          "times_unused", "judge_misfit", "judge_checked", "on", "on_mode", "load", "category", "skill",
          "ages", "breaks_when", "when_ok", "ages_source", "said")

# ---- secret redaction (auto-written notes carry raw prompt text) --------------
REDACTIONS = [
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[redacted jwt]"),
    # sk- keys may hold ':' and '.': LM Studio's are sk-lm-<id>:<secret>, and the colon once let one through into a note
    (re.compile(r"\b(sk-[A-Za-z0-9_:.-]{16,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"), "[redacted key]"),
    (re.compile(r"(?i)\b([A-Z_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PWD)[A-Z_]*)\s*[=:]\s*\S+"), r"\1=[redacted]"),
    (re.compile(r"(?i)\bpassword\s+for\s+\S+\s*:\s*\S+"), "password for [redacted]"),
    (re.compile(r"\b[A-Za-z0-9+/]{60,}={0,2}\b"), "[redacted blob]"),
]


def redact(text: str) -> str:
    for rx, repl in REDACTIONS:
        text = rx.sub(repl, text)
    return text


def now_dt() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def now() -> str:
    return now_dt().isoformat(timespec="seconds")


def parse_iso(iso: str | None) -> dt.datetime | None:
    """Everything we write is UTC, but a hand-edited or imported payload can arrive without a zone, and a naive one
    subtracted from now() raises, which would take down every read that formats it."""
    if not iso:
        return None
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def days_ago(iso: str | None) -> int | None:
    d = parse_iso(iso)
    return (now_dt() - d).days if d else None


def relative_day(iso: str | None) -> str:
    n = days_ago(iso)
    if n is None:
        return "undated"
    return "today" if n == 0 else "yesterday" if n == 1 else f"{n}d ago"


import events  # noqa: E402
import locks  # noqa: E402
import pathkey  # noqa: E402
import presence  # noqa: E402
import resources  # noqa: E402
import selector  # noqa: E402  (fails soft; every path falls back to cosine)

events.set_redactor(redact)

ALL = "*"


def _scopes_config() -> dict:
    try:
        with open(os.environ.get("LESSONS_SCOPES_CONFIG") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "scopes.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


SCOPES_CONFIG = _scopes_config()
# Retired scope names still work: a session started before a rename, another device's older hooks, or a memory text
# naming the old scope. org:personal became org:side-projects on 2026-09-15, when `personal` became a category.
SCOPE_ALIASES = {"org:personal": "org:side-projects", **SCOPES_CONFIG.get("scope_aliases", {})}
SCOPE_CATEGORIES = {"org:side-projects": "project", **SCOPES_CONFIG.get("categories", {})}
# Projects Artem has finished or left: their memories were archived, and anything still active there is a leftover
# (a note or handoff written after the archive). The weekly cleanup archives them (do_cleanup_worklist).
RETIRED_SCOPES = set(SCOPES_CONFIG.get("retired_scopes", []))

# ---- domains -------------------------------------------------------------------
# A domain walls a session off from everything outside it (Artem, 2026-10-15: "work chat shouldn't know about mutuals
# project at all"). A session in a domain gets only that domain's memories plus global ones. One-way: sessions outside
# every domain see everything as before, including the weekly review. Measured before: in one TruthSystems charter session (8255d0ff, 291 prompts)
# 646 of 1,004 memories delivered came from other projects, nearly all through the embedding fallback.
# A memory belongs to the domain of its scope's org: org:<x> directly, repo:/dir: scopes through the org the hooks
# report them with (learned from every hook request, kept in logs/scope-orgs.json). Global memories are everywhere.
# Which domain a request is in comes from the hook body ("domain") or, for MCP tool calls, the X-Memex-Domain header
# that tools/mcp_headers.py sends; None (an old hook, a tool, the review) means no filtering at all.
DOMAINS = SCOPES_CONFIG.get("domains", {})
SCOPE_ORGS_FILE = os.path.join(events.LOG_DIR, "scope-orgs.json")
REQ_DOMAIN: contextvars.ContextVar = contextvars.ContextVar("memex_domain", default=None)


def _load_scope_orgs() -> dict:
    try:
        with open(SCOPE_ORGS_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        pass
    learned = {}                                    # first run: what the hooks have reported so far, latest wins
    try:
        for line in open(os.path.join(events.LOG_DIR, "events.jsonl"), errors="ignore"):
            if '"scope": "' in line and ('"http.prompt"' in line or '"http.context"' in line):
                try:
                    sc = parse_scopes(json.loads(line).get("scope") or "")
                except ValueError:
                    continue
                orgs = [x for x in sc if x.startswith("org:")]
                for x in sc:
                    if orgs and not x.startswith(("org:", "global")):
                        learned[x] = orgs[0]
    except OSError:
        pass
    return learned


_SCOPE_ORGS: dict = {}


def learn_scopes(scopes: list[str]) -> None:
    """Remember which org each repo:/dir: scope was reported with, so its memories land in the right domain."""
    global _SCOPE_ORGS
    if not _SCOPE_ORGS:
        _SCOPE_ORGS = _load_scope_orgs() or {"_": ""}
    orgs = [x for x in scopes if x.startswith("org:")]
    if not orgs:
        return
    changed = False
    for x in scopes:
        if not x.startswith(("org:", "global")) and _SCOPE_ORGS.get(x) != orgs[0]:
            _SCOPE_ORGS[x] = orgs[0]
            changed = True
    if changed:
        try:
            tmp = SCOPE_ORGS_FILE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(_SCOPE_ORGS, fh)
            os.replace(tmp, SCOPE_ORGS_FILE)
        except OSError:
            pass


def memory_domain(scope: str) -> str:
    """The domain a memory with this scope belongs to, "" for none (global, or an org in no domain)."""
    if not _SCOPE_ORGS:
        learn_scopes([])
    scope = canonical_scope(scope)
    org = scope if scope.startswith("org:") else _SCOPE_ORGS.get(scope, "")
    for name, d in DOMAINS.items():
        if org in d.get("orgs", []) or scope in d.get("scopes", []):
            return name
    return ""


def in_domain(l: dict, dom) -> bool:
    return not dom or l.get("scope") == "global" or memory_domain(l.get("scope") or "") == dom


def domain_filter(rows: list[dict], dom=...) -> list[dict]:
    dom = REQ_DOMAIN.get() if dom is ... else dom
    return rows if not dom else [l for l in rows if in_domain(l, dom)]


class DomainHeader:
    """ASGI wrapper: the caller's domain from X-Memex-Domain (hooks via hooks/server_auth.py, MCP sessions via
    tools/mcp_headers.py) into REQ_DOMAIN for the whole request, so every route and tool call sees it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        dom = None
        if scope.get("type") == "http":
            for k, v in scope.get("headers") or []:
                if k == b"x-memex-domain":
                    dom = v.decode("latin-1").strip()
                    dom = dom if dom in DOMAINS else ""
                    break
        token = REQ_DOMAIN.set(dom)
        try:
            await self.app(scope, receive, send)
        finally:
            REQ_DOMAIN.reset(token)


def canonical_scope(scope: str) -> str:
    return SCOPE_ALIASES.get(scope, scope)


def default_category(scope: str) -> str:
    return SCOPE_CATEGORIES.get(canonical_scope(scope), "work")


def parse_scopes(scope: str | None) -> list[str]:
    """'repo:x,org:y' -> ['repo:x', 'org:y', 'global']; global is always included.
    'all' (or '*') means every project: no scope filter at all."""
    raw = list(dict.fromkeys(canonical_scope(s.strip()) for s in (scope or "").split(",") if s.strip()))
    if any(r in ("all", ALL) for r in raw):
        return [ALL]
    if "global" not in raw:
        raw.append("global")
    return raw


def primary_scope(scopes: list[str]) -> str:
    """The most specific scope in a list: repo beats org beats global."""
    for pref in ("repo:", "dir:", "org:"):
        hit = next((s for s in scopes if s.startswith(pref)), None)
        if hit:
            return hit
    return "global"


def known_scopes() -> list[str]:
    rows = memory.get_all(filters={"user_id": USER}, top_k=5000).get("results", [])
    return sorted({(r.get("metadata") or {}).get("scope") or "global" for r in rows})


def memory_text(kind: str, trigger: str, rule: str) -> str:
    # This is what gets embedded, so it carries only what recall should match on.
    label = KINDS.get(kind, KINDS["lesson"])[0]
    return f"[{kind}]\nWHEN: {trigger}\n{label}: {rule}"


def to_lesson(r: dict) -> dict:
    md = r.get("metadata") or {}
    out = {"id": r["id"], "score": r.get("score")}
    for k in FIELDS:
        out[k] = md.get(k)
    out["kind"] = out["kind"] or "lesson"
    out["category"] = out["category"] if out["category"] in CATEGORIES else "work"   # recorded before categories: work
    out["provenance"] = out["provenance"] or "observed"
    # mem0 reserves created_at and updated_at: they never survive in metadata, only at the top level of
    # the result. Reading them from metadata alone left updated_at None, which made the purge sweep fall
    # back to the creation date and delete records the moment they were retired.
    out["created_at"] = out["created_at"] or r.get("created_at")
    out["updated_at"] = out["updated_at"] or r.get("updated_at") or out["created_at"]
    out["confidence"] = float(out["confidence"] if out["confidence"] is not None else START_CONF)
    for k in ("times_recalled", "times_helped", "times_contradicted"):
        out[k] = int(out[k] or 0)
    out["last_verified_at"] = out["last_verified_at"] or out["created_at"]
    return out


def is_expired(l: dict) -> bool:
    exp = parse_iso(l.get("expires_at"))
    return bool(exp and exp < now_dt())


def prov_label(l: dict) -> str:
    p = l.get("provenance") or "observed"
    if p.startswith("verified"):
        src = p.split(":", 1)[1].strip() if ":" in p else ""
        return f"verified{' (' + src[:60] + ')' if src else ''}"
    return "INFERRED, never checked against a source" if p == "inferred" else "observed"


def fmt(l: dict, brief: bool = False) -> str:
    if l["kind"] == "note":
        meta = [l["scope"], relative_day(l["created_at"])]
        if l.get("score") is not None:
            meta.append(f"match {l['score']:.2f}")
        if l.get("tags"):
            tags = l["tags"] if isinstance(l["tags"], list) else str(l["tags"]).split(",")
            meta += [t for t in tags if t in ("constraint", "auto", "handoff")]
        if l.get("status") and l["status"] not in ("active",):
            meta.append(l["status"])
        return f"- [{l['id']}] ({', '.join(meta)})\n" + "\n".join("  " + ln for ln in str(l["rule"]).splitlines())
    meta = [l["kind"], l["scope"], f"confidence {l['confidence']:.2f}", prov_label(l)]
    if l.get("status") == "archived":
        meta.insert(0, "ARCHIVED")
    if l.get("score") is not None:
        meta.append(f"match {l['score']:.2f}")
    age, ver = days_ago(l["created_at"]), days_ago(l["last_verified_at"])
    if age is not None:
        meta.append(f"recorded {age}d ago")
    if ver is not None and ver != age:
        meta.append(f"confirmed {ver}d ago")
    over = unconfirmed_days(l)
    if over is not None:  # the class, not the kind default: a rule wrongly filed as snapshot should read as one
        meta.append(f"{ages_of(l['kind'], l.get('ages'))}, unconfirmed for {ver}d: re-check before relying on it")
    elif l["kind"] == "fact" and ver is not None and ver >= UNVERIFIED_WARN_DAYS:
        meta.append("STALE, check before relying on it")
    elif ages_of(l["kind"], l.get("ages")) == "historical":
        meta.append("a dated result: still true, may no longer be relevant")
    if l.get("status") and l["status"] != "active":
        meta.append(l["status"])
    label = KINDS.get(l["kind"], KINDS["lesson"])[0]
    lines = [f"- [{l['id']}] ({', '.join(meta)})",
             f"  WHEN:  {l['trigger']}",
             f"  {label + ':':6s} {l['rule']}"]
    if l.get("said"):
        lines.append(f"  SAID:  \"{l['said']}\" (Artem's own words; the rule reaches as far as these do)")
    if l.get("wrong_prior"):
        # Was "NOT:", which reads as a prohibition: a session and a reviewer model both took "NOT: never drive prod" as
        # an order, while it records the belief that proved false (2026-09-15 re-ask for an approved prod token,
        # 2026-09-17 contradiction scan). Say what it is.
        lines.append(f"  WRONG: {l['wrong_prior']} (a belief that proved false: do not act on it)")
    if l.get("verify"):
        lines.append(f"  CHECK: {l['verify']}")
    if l.get("evidence") and not brief:
        lines.append(f"  WHY:   {str(l['evidence']).splitlines()[0]}")
    return "\n".join(lines)


def base_filters(scopes: list[str] | None = None, status: str | None = "active", kind: str | None = None) -> dict:
    f = {"user_id": USER}
    if status and status != "any":
        f["status"] = status
    if scopes and ALL not in scopes:
        f["scope"] = {"in": sorted(set(scopes))}
    if kind:
        f["kind"] = kind
    return f


def resolve_id(mid: str) -> str:
    """Full id for a unique prefix. Hooks, reports and the Stop-hook check-in all show 8-character ids, and on
    2026-09-10 lesson_feedback and lesson_supersede both failed with "no memory with id" when handed one."""
    mid = (mid or "").strip()
    if not re.fullmatch(r"[0-9a-f-]{6,36}", mid):
        return mid
    ids = [l["id"] for l in all_lessons(None, None, None, include_hidden=True)]
    if len(mid) >= 36:
        if mid in ids:
            return mid
        # 2026-09-11: a session padded the check-in's 8-char id into "0d7c7795-0000-0000-0000-000000000000"
        mid = mid[:8]
    hits = [i for i in ids if i.startswith(mid)]
    if len(hits) > 1:
        raise ValueError(f"id prefix {mid} matches {len(hits)} memories; pass more of it")
    return hits[0] if hits else mid


def get_lesson(mid: str, include_hidden: bool = False) -> dict:
    mid = resolve_id(mid)
    try:
        r = memory.get(mid)
    except Exception:  # noqa: BLE001  (Qdrant rejects non-UUID ids with a raw 400)
        r = None
    if not r or not (r.get("metadata") or {}).get("status"):
        raise ValueError(f"no memory with id {mid}")
    l = to_lesson(r)
    if hidden(l) and not include_hidden:
        raise ValueError(f"{mid[:8]} is a personal memory, and personal memories are turned off on this server")
    return l


def patch(mid: str, **fields) -> dict:
    memory.update(mid, metadata={**fields, "updated_at": now()})
    selector.mark_stale()                  # status, confidence, text: anything here can change what may be selected
    return get_lesson(mid, include_hidden=True)


def drop_expired(rows: list[dict]) -> list[dict]:
    """Expired notes are retired lazily the first time they are seen."""
    keep = []
    for l in rows:
        if l["status"] == "active" and is_expired(l):
            patch(l["id"], status="expired")
            continue
        keep.append(l)
    return keep


def hidden(l: dict) -> bool:
    """A personal memory while personal memories are off: not shown anywhere, not selectable, not fetchable."""
    return l.get("category") == "personal" and not PERSONAL_ENABLED


def visible(rows: list[dict]) -> list[dict]:
    return [l for l in rows if not hidden(l)]


def check_category(category: str | None, scope: str = "global") -> str:
    category = (category or default_category(scope)).strip().lower()
    if category not in CATEGORIES:
        raise ValueError(f"category must be one of: {', '.join(CATEGORIES)}")
    return category


class PersonalOff(ValueError):
    pass


# The default scan covers the whole store. It used to stop at 500: the store passed 500 points on 2026-09-22 (540: 319
# active, 174 superseded), the newest memories fell off the end, and lesson_classify, lessons_get and lesson_supersede
# answered "no memory with id df0834d2" for active memories, full id or prefix. Active memories alone grow ~30 a day
# (286 on 09-21, 349 on 09-23), so every active-only caller (session-start block, selector index) would hit the same
# cut within days. Callers that want a page pass their own limit.
WHOLE_STORE = 100_000


# The whole-store reads behind every hook route, cached briefly and fetched one at a time. On 2026-12-09 ~25 sessions
# sent 568 /actions/rules requests in 30 minutes; each read the whole store (a Qdrant scroll of ~1,400 points) in the
# shared thread pool, the queue grew faster than it drained, and every route waited 12 to 25 minutes behind it. A write
# from this server (memory_sync.SyncedMemory) or from a peer (memory_sync.Store) drops the cache at once; recall
# counters alone do not, since nothing that reads these lists depends on them within LIST_TTL_S.
LIST_TTL_S = float(os.environ.get("LESSONS_LIST_TTL", "20"))
COUNTER_ONLY = {"times_recalled"}
_LIST_GEN = [0]
_LIST_CACHE: dict = {}
_LIST_LOCKS: dict = {}
_LIST_GUARD = threading.Lock()


def store_changed(fields: set | None = None) -> None:
    if fields and fields <= COUNTER_ONLY:
        return
    _LIST_GEN[0] += 1


def _get_all(filters: dict, limit: int) -> dict:
    key = (json.dumps(filters, sort_keys=True, default=str), limit)

    def fresh():
        hit = _LIST_CACHE.get(key)
        return hit if hit and hit[0] == _LIST_GEN[0] and time.monotonic() - hit[1] < LIST_TTL_S else None

    hit = fresh()
    if hit:
        return hit[2]
    with _LIST_GUARD:
        lock = _LIST_LOCKS.setdefault(key, threading.Lock())
    with lock:                             # one read per key at a time; the rest wait for it and share the answer
        hit = fresh()
        if hit:
            return hit[2]
        gen = _LIST_GEN[0]                 # a write during the read leaves this entry already out of date
        res = memory.get_all(filters=filters, top_k=limit)
        _LIST_CACHE[key] = (gen, time.monotonic(), res)
        return res


def all_lessons(scopes: list[str] | None = None, status: str | None = "active", kind: str | None = None,
                limit: int = WHOLE_STORE, include_hidden: bool = False) -> list[dict]:
    res = _get_all(base_filters(scopes, status, kind), limit)
    rows = [to_lesson(r) for r in res.get("results", [])]
    if not include_hidden:
        rows = visible(rows)
    return drop_expired(rows) if status == "active" else rows


def near_duplicates(kind: str, trigger: str, rule: str, exclude: str | None = None,
                    threshold: float = NEAR_SCORE) -> list[dict]:
    """Stored memories close enough to this text to be worth the writer's attention, best first.

    Returns everything from NEAR_SCORE up, scores included; do_record decides which of them may REFUSE a write
    and which are only a hint. Reviewed every refusal in logs/events.jsonl from 2026-09-10 to 09-19 (12 of
    them, against 119 records): every single one was followed by a write 6 to 40 seconds later, so the gate has
    never lost a memory - but 7 of the 12 were wrong and cost a turn each. The five it got right (the writer
    folded its text into the existing memory instead of storing a second copy) all scored >= 0.91 and were in
    the same scope; the five wrong same-scope ones scored 0.79 to 0.87 and were forced through unchanged; and
    the one high-scoring wrong refusal crossed scopes - the side-projects rule "do not design for backward
    compatibility here" blocked by the GLOBAL rule "keep APIs backward compatible" at 0.923, the same situation
    with the opposite instruction. No threshold separates that pair, and no embedder will: nomic scores the two
    instructions 0.850 on their own, because it reads topic, not polarity.
    """
    res = memory.search(memory_text(kind, trigger, rule), filters=base_filters(None, "active"), top_k=5,
                        threshold=threshold)
    return visible([to_lesson(r) for r in res.get("results", []) if r["id"] != exclude])


# ---- core operations ---------------------------------------------------------
# What makes a memory hard to use, checked when it is written (a nudge back) and every day over the whole store
# (GET /lessons/hygiene, tools/memory_hygiene.py, daily review). On 2026-09-17 a manual review found 178 memories with
# no `ages` class, 22 imported memories whose WHEN was a title the selector could not match to a task, and three 6k-char
# rules cut off mid-sentence: all fixable by rule, none caught when written.
SITUATION_STARTS = ("when", "whenever", "before", "after", "while", "about", "any", "anything", "a", "an", "the",
                    "need", "needing", "artem", "user", "users", "someone", "if", "on", "during", "once", "every",
                    "each", "for", "in", "at", "from", "to", "with", "choosing", "deciding", "just", "you", "your")
# a symptom a session is looking at is a situation too: "cloud-sql-proxy fails with ...", "CI prints ...", "X returns ..."
SYMPTOM = re.compile(r"\b(fails?|failing|failed|prints?|returns?|returned|throws?|errors?|crash(es|ed)?|stalls?|"
                     r"restarts?|killed|hangs?|shows?|not (arriving|working|loading|found)|is (down|slow|missing)|"
                     r"times? out|timed out|refuses?|rejects?|breaks?)\b", re.I)
RULE_MAX_CHARS = int(os.environ.get("LESSONS_RULE_MAX_CHARS", "2500"))
# Only kinds that reach sessions without being asked for pay their length every session. A finding is recalled when it
# fits, so its length is its content: on 2026-09-17 a model trimming 12 long findings to 2,400 chars dropped 30-70% of
# their commands, paths and ids.
LENGTH_CHECKED_KINDS = ("lesson", "preference", "fact")


def when_problem(trigger: str) -> str:
    """"" when the WHEN reads as a situation someone is in, else why it reads like a title. A title ("Local SVG demo —
    OmniSVG on the 3090", "Key research findings on X") names a topic; the selector matches WHEN against a task, and a
    task is something a session is about to do or is seeing."""
    t = " ".join((trigger or "").split())
    if len(t) < 25:
        return "too short to describe a situation"
    words = re.findall(r"[A-Za-z']+", t)
    first = words[0].lower() if words else ""
    if first in ("never", "always", "don't", "do", "dont", "start", "close", "carry", "use", "avoid", "keep", "stop"):
        return f"is a rule, not a situation (starts with {words[0]!r}): move the instruction to DO and say when it applies"
    if first.endswith("ing") or first in SITUATION_STARTS or SYMPTOM.search(" ".join(t.split()[:14])):
        return ""
    return f"reads like a title (starts with {words[0]!r}): say what a session is doing or seeing when it applies"


def when_hash(trigger: str | None) -> str:
    return hashlib.sha1((trigger or "").encode()).hexdigest()[:12]


# A rule must open with what to do or what is true: the selector index and the shortlist show only its first 120-300
# chars. On 2026-09-24, 14 of 317 opened with background ("Measured 2026-09-18 over...", "Since 2026-09-21...", a bare
# date) and 41 had a first sentence over 240 chars.
LEAD_PREAMBLE = re.compile(r"^\s*(measured|re-?measured|since\b|on \d{4}|\d{4}-\d\d-\d\d|state of|observed|idea\b|"
                           r"context\b|background|history\b|as of\b|update\b|note:)", re.I)
LEAD_MAX_CHARS = 300
PROJECT_NAMES = re.compile(r"\b(platform|speechify|llm[- ]service|persona|mutuals|wynwallet|lessons-mem0|memex|face-gen|"
                           r"comfyui)\b", re.I)


def lead_problem(rule: str) -> str:
    r = (rule or "").strip()
    if LEAD_PREAMBLE.search(r):
        return "opens with background: move the instruction or finding to the front, keep the rest word for word"
    m = re.search(r"(?<=[.!?])\s|\n", r)
    first = r[:m.start()] if m else r
    if len(first) > LEAD_MAX_CHARS:
        return f"first sentence is {len(first)} chars: open with a short instruction or finding, detail after"
    return ""


def rule_problem(rule: str, kind: str = "lesson") -> str:
    r = rule or ""
    if re.search(r"\[truncated at \d+ chars", r):
        return "cut off at import: restore the full text from its source (split it if it covers several situations)"
    if kind in LENGTH_CHECKED_KINDS and len(r) > RULE_MAX_CHARS:
        return (f"{len(r)} chars (over {RULE_MAX_CHARS}) in a {kind}, which reaches sessions unasked: split it into "
                f"focused memories, keeping every command, path and id")
    return ""


def ages_of(kind: str, ages: str | None) -> str:
    """The class given, else the kind's prior (right about two thirds of the time; the session is asked to say)."""
    a = (ages or "").strip().lower()
    if a and a not in AGES:
        raise ValueError(f"ages must be one of: {', '.join(AGES)}")
    return a or AGES_BY_KIND.get(kind, "durable")


def unconfirmed_days(l: dict) -> float | None:
    """Days past this memory's recheck window, or None while it is inside it (or never rechecked)."""
    window = RECHECK_DAYS.get(l.get("ages") or AGES_BY_KIND.get(l.get("kind"), "durable"), 0.0)
    if not window:
        return None
    since = days_ago(l.get("last_verified_at"))
    return since - window if since is not None and since > window else None


def do_record(kind: str, trigger: str, rule: str, evidence: str, scope: str, tags: list[str],
              verify: str = "", force: bool = False, expires_at: str | None = None,
              provenance: str = "observed", wrong_prior: str = "", status: str = "active",
              category: str | None = None, ages: str | None = None, breaks_when: str = "",
              ages_source: str | None = None, said: str = "") -> dict | list[dict]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of: {', '.join(KINDS)}")
    category = check_category(category, canonical_scope(scope))
    if category == "personal" and not PERSONAL_ENABLED:
        events.note(written=False, reason="personal_off", kind=kind, scope=scope)
        raise PersonalOff(PERSONAL_OFF)
    if not trigger.strip() or not rule.strip():
        raise ValueError("trigger and rule are both required")
    if "," in scope:
        # A session working across projects is handed a scope LIST for recall. Rather than rejecting it
        # on write and having the memory land wherever the default points, take the most specific one.
        scope = primary_scope([s.strip() for s in scope.split(",") if s.strip()])
    scope = canonical_scope(scope.strip())
    if provenance.split(":", 1)[0] not in PROVENANCE:
        raise ValueError(f"provenance must start with one of: {', '.join(PROVENANCE)}")
    hint: list[dict] = []
    if not force:
        # Two gates, not one. Refuse only a same-scope match at DUPLICATE_SCORE or above: that is the only band
        # where refusing ever helped (the writer merged instead of storing a second copy). Everything else -
        # another scope, or the same scope below it - is written and handed back as `near`, so the writer can
        # still call lesson_supersede if it really is one memory. Refusing those only cost turns.
        near = near_duplicates(kind, trigger, rule)
        dups = [d for d in near if d["scope"] == scope and (d.get("score") or 0) >= DUPLICATE_SCORE]
        if dups:
            events.note(written=False, reason="duplicate", kind=kind, scope=scope,
                        dup_ids=[d["id"][:8] for d in dups])
            return dups
        hint = [{"id": d["id"][:8], "scope": d["scope"], "score": round(d.get("score") or 0, 3)}
                for d in near]
        if hint:
            events.note(near_not_refused=hint, kind=kind, scope=scope)
    ts = now()
    md = {
        "kind": kind, "scope": scope, "tags": tags, "trigger": trigger, "rule": rule, "evidence": evidence,
        "verify": verify, "provenance": provenance, "wrong_prior": wrong_prior, "confidence": START_CONF,
        "times_recalled": 0, "times_helped": 0, "times_contradicted": 0, "status": status,
        "superseded_by": "", "created_at": ts, "last_verified_at": ts, "expires_at": expires_at or "",
        "category": category, "ages": ages_of(kind, ages), "breaks_when": breaks_when.strip(),
        "said": redact((said or "").strip())[:1500],
        # "kind" = the kind's default, nobody judged it; "session" = the writer said; "review" = lesson_classify.
        # Without this a defaulted class looks decided and never reaches the hygiene worklist.
        "ages_source": ages_source or ("session" if ages else "kind"),
    }
    res = memory.add([{"role": "user", "content": memory_text(kind, trigger, rule)}],
                     user_id=USER, metadata=md, infer=False)
    results = res.get("results") or []
    if not results:
        raise RuntimeError(f"mem0 stored nothing: {res}")
    events.note(written=True, id=results[0]["id"][:8], kind=kind, scope=scope, category=category, provenance=provenance,
                has_verify=bool(verify), has_wrong_prior=bool(wrong_prior), forced=force, ages=md["ages"],
                has_breaks_when=bool(md["breaks_when"]))
    selector.mark_stale()
    written = get_lesson(results[0]["id"])
    if hint:
        # Named, not blocked: the writer sees what this nearly duplicates and can lesson_supersede it instead.
        written["near"] = hint
    return written


NOTE_SECTIONS = (("constraints", "CONSTRAINTS IN FORCE"), ("decisions", "DECIDED"),
                 ("artifacts", "ARTIFACTS"), ("next_step", "NEXT"))


def note_body(text: str, constraints: list[str], decisions: list[str], artifacts: list[str], next_step: str) -> str:
    parts = []
    if text:
        parts.append(text.strip())
    for key, label in NOTE_SECTIONS:
        val = {"constraints": constraints, "decisions": decisions, "artifacts": artifacts, "next_step": next_step}[key]
        if not val:
            continue
        if isinstance(val, str):
            parts.append(f"{label}: {val.strip()}")
        else:
            parts.append(label + ":\n" + "\n".join(f"  - {v}" for v in val))
    return redact("\n".join(parts))[:4000]


def do_note(text: str, scope: str, ttl_days: int, tags: list[str], constraints: list[str] | None = None,
            decisions: list[str] | None = None, artifacts: list[str] | None = None, next_step: str = "",
            category: str | None = None) -> dict:
    body = note_body(text, constraints or [], decisions or [], artifacts or [], next_step)
    if not body.strip():
        raise ValueError("empty note")
    # Identical auto-written notes (same session re-firing a hook) are collapsed rather than duplicated.
    digest = hashlib.sha1(body.encode()).hexdigest()[:12]
    for existing in all_lessons([scope], "active", "note"):
        if hashlib.sha1(str(existing["rule"]).encode()).hexdigest()[:12] == digest:
            events.note(written=False, reason="identical_note", id=existing["id"][:8], scope=scope)
            return existing
    exp = (now_dt() + dt.timedelta(days=max(1, ttl_days))).isoformat(timespec="seconds")
    # The trigger has to distinguish one note from another, or every note in a scope embeds to nearly
    # the same point: recall cannot tell them apart and the duplicate sweep flags them all.
    gist = " ".join(re.sub(r"\s+", " ", body).split()[:14])
    trigger = f"Recent work in {scope} around {now()[:10]}: {gist}"
    return do_record("note", trigger, body, "", scope, tags, "", force=True, expires_at=exp,
                     provenance="observed", category=category)


def cosine_recall(situation: str, scopes: list[str], limit: int, kind: str | None,
                  min_score: float = RECALL_MIN_SCORE, count: bool = True, max_gap: float = RECALL_MAX_GAP,
                  status: str = "active") -> list[dict]:
    # No scope filter: the selector ranks the WHOLE index and freely picks across scopes (the log records those
    # as cross_scope), so filtering here made the fallback structurally blind to memories the selector would
    # have chosen. Measured 2026-09-19 on 483 prompts rebuilt from logs/events.jsonl with the scopes each
    # session really had, after discarding 157 cases whose cross-scope label judges called selector over-reach:
    # filtered 51%@3 / 65%@15 against 56% / 75% unfiltered, with the gold unreachable in 18% of prompts -
    # 46 prompts gained at k=15 against 12 lost, p=8.2e-06. Scope stays a tie-break below, it is no longer a
    # gate; the min_score floor and RECALL_MAX_GAP still decide what is good enough to deliver.
    res = memory.search(situation, filters=base_filters(None, status, kind), top_k=max(limit * 3, 10),
                        threshold=0.0)
    raw = res.get("results", [])
    hits = drop_expired(domain_filter(visible([to_lesson(r) for r in raw if (r.get("score") or 0) >= min_score])))
    events.note(cosine_candidates=len(raw), cosine_floor=min_score,
                cosine_top=round(max((r.get("score") or 0) for r in raw), 3) if raw else None,
                cosine_above_floor=len(hits))
    specific = [s for s in scopes if s != "global"]
    for h in hits:
        # Semantic similarity decides; confidence and scope specificity only break near-ties.
        h["_rank"] = (h["score"] or 0) + 0.10 * h["confidence"] + (0.05 if h["scope"] in specific else 0)
    hits.sort(key=lambda h: h["_rank"], reverse=True)
    if hits:
        best = hits[0]["score"] or 0
        hits = [h for h in hits if (h["score"] or 0) >= best - max_gap]
    hits = hits[:limit]
    events.note(n=len(hits), ids=[h["id"][:8] for h in hits],
                scores=[round(h["score"] or 0, 3) for h in hits])
    if count:
        for h in hits:
            memory.update(h["id"], metadata={"times_recalled": h["times_recalled"] + 1})
    return hits


def do_recall(*args, **kwargs) -> list[dict]:
    """_do_recall, with the request's domain applied to whatever path answered (selector or cosine)."""
    return domain_filter(_do_recall(*args, **kwargs))


def _do_recall(situation: str, scopes: list[str], limit: int, kind: str | None,
              min_score: float = RECALL_MIN_SCORE, count: bool = True, timeout: float | None = None,
              cosine_fallback: bool = True, purpose: str = "recall", context: str | None = None,
              outage: dict | None = None, fallback: tuple[int, float] | None = None) -> list[dict]:
    """Ask the selector model which memories bear on this situation; fall back to cosine if it cannot
    answer. A `kind` filter always goes to cosine: the selector's index deliberately excludes notes and
    is not built per kind.

    The selector returning [] is an answer ("nothing here applies") and is honoured. Returning None is an
    outage, and only then does cosine run.
    """
    events.note(scopes=scopes, kind=kind, limit=limit, **events.text_fields("situation", situation))
    # Notes are the one kind the selector cannot serve: its index leaves them out on purpose.
    if kind == "note":
        events.note(path="cosine", reason="kind_note")
        return cosine_recall(situation, scopes, limit, kind, min_score, count)
    if context:
        events.note(**events.text_fields("context", context))
    # Redacted before it leaves for the selector host: context carries earlier prompts, and a pasted key in
    # one of those is exactly the thing that must not be shipped around the network or logged.
    # A domain session (scopes.json) may also be answered by models kept for its domain, e.g. a paid key for work,
    # from an index of only its domain's and global memories. Requests a peer relays (/selector/select) carry no
    # domain, so a key on this device is never spent, nor its index sent, for another machine.
    dom = REQ_DOMAIN.get() or None
    picked = selector.select(redact(situation), scopes, lambda: all_lessons(None, "active", None), limit,
                             context=redact(context) if context else None, timeout=timeout, kind=kind,
                             purpose=purpose, domain=dom,
                             domain_loader=(lambda: domain_filter(all_lessons(None, "active", None), dom)) if dom else None)
    if picked is None:
        err = selector.index_status()["last_error"]
        if outage is not None:
            outage["down"] = True
        if not cosine_fallback:
            # With the keyword gate gone every prompt reaches here. Falling back to cosine on each of them
            # during an outage would bring back exactly the noise the selector replaced.
            events.note(path="none", reason="selector_unavailable_no_fallback", selector_error=err, n=0)
            return []
        events.note(path="cosine", reason="selector_unavailable", selector_error=err)
        f_limit, f_gap = fallback or (limit, RECALL_MAX_GAP)      # (how many, how close to the best) on this path
        return cosine_recall(situation, scopes, f_limit, kind, min_score, count, max_gap=f_gap)
    if not picked:
        events.note(path="selector", reason="selector_none", n=0, ids=[])
        return []
    # the index is append-only between compactions, so a pick can name a line whose memory was replaced since
    resolved = selector.resolve_picks(picked, current_version)
    if resolved != picked:
        events.note(picked_stale=[p for p in picked if p not in resolved] or None)
        picked = resolved
        if not picked:
            events.note(path="selector", reason="selector_stale_only", n=0, ids=[])
            return []
    by_prefix = {l["id"][:8]: l for l in all_lessons(None, "active", None)}
    unknown = [p for p in picked if p not in by_prefix]
    hits = drop_expired([by_prefix[p] for p in picked if p in by_prefix])
    if kind:
        wrong = [h["id"][:8] for h in hits if h["kind"] != kind]
        hits = [h for h in hits if h["kind"] == kind]
        events.note(dropped_wrong_kind=wrong or None)
    events.note(path="selector", n=len(hits), ids=[h["id"][:8] for h in hits],
                picked_raw=picked, unknown_ids=unknown or None,
                cross_scope=[h["id"][:8] for h in hits if h["scope"] not in scopes] or None)
    for h in hits:
        h["score"] = None          # nothing was scored; do not invent a number for the renderer
        h["_via"] = "selector"
    if count:
        for h in hits:
            memory.update(h["id"], metadata={"times_recalled": h["times_recalled"] + 1})
    return hits


def current_version(mid: str) -> str:
    """Follow superseded_by to the memory that replaced this one. A session holding an old id (from its start block
    or an earlier delivery) otherwise credits a dead record: on 2026-09-11 a "helped" landed on 8d1c4e3e, replaced
    the day before by 3b4a67b0."""
    for _ in range(10):
        l = get_lesson(mid)
        if l.get("status") != "superseded" or not l.get("superseded_by"):
            return l["id"]
        mid = l["superseded_by"]
    return mid


def do_feedback(mid: str, outcome: str, note: str, source: str = "", account: str = "") -> dict:
    if outcome not in DELTA:
        raise ValueError(f"outcome must be one of: {', '.join(DELTA)}")
    asked = resolve_id(mid)
    mid = current_version(asked)
    if mid != asked:
        events.note(forwarded_from=asked[:8])
        note = f"(reported against superseded {asked[:8]}) {note}".strip()
    l = get_lesson(mid)
    if outcome == "not_used":
        events.note(id=mid[:8], outcome=outcome, kind=l["kind"], scope=l["scope"], account=account or None)
        return patch(mid, times_unused=int(l.get("times_unused") or 0) + 1)
    helped = l["times_helped"] + (outcome in ("helped", "confirmed"))
    contra = l["times_contradicted"] + (outcome == "contradicted")
    conf = max(0.0, min(1.0, l["confidence"] + DELTA[outcome]))
    # A memory that keeps being wrong retires itself rather than quietly misleading later sessions.
    status = "retired" if (conf <= RETIRE_BELOW or (contra >= 2 and contra > helped)) else l["status"]
    evidence = l["evidence"] or ""
    if note:
        # the account goes with the report: MCP servers and config differ between Artem's accounts, so a
        # contradiction from one can be true only there (growthbook, 2026-09-08)
        evidence = f"{evidence}\n[{outcome} {now()[:10]}{', ' + account if account else ''}] {note}".strip()
    fields = dict(confidence=conf, times_helped=helped, times_contradicted=contra, status=status, evidence=evidence)
    if outcome in ("helped", "confirmed"):
        fields["last_verified_at"] = now()
    # Only a source upgrades provenance: recall alone never turns an inference into a verified fact.
    if source and outcome in ("confirmed", "helped"):
        fields["provenance"] = f"verified:{source}"
    events.note(id=mid[:8], outcome=outcome, kind=l["kind"], scope=l["scope"],
                conf_before=round(l["confidence"], 2), conf_after=round(conf, 2),
                retired=status == "retired" and l["status"] != "retired", has_source=bool(source), account=account or None)
    return patch(mid, **fields)


JUDGE_WEIGHT = 0.5          # a judged verdict moves confidence half as far as a session's own feedback
# Only "followed" moves confidence. wrong_memory is the selector's mistake, not the memory's (on 59 labelled
# deliveries 4 of 24 such verdicts were false, and a good memory sent to the wrong task is still good), so it only
# counts as judge_misfit. The judge cannot tell whether a memory is TRUE: its "contradicted" goes to a person.
JUDGE_VERDICTS = {"followed": "helped"}


def do_judged_feedback(mid: str, verdict: str, delivery: str) -> dict:
    """Feedback inferred by tools/judge_feedback.py from what a session did after a memory was shown to it.

    Weaker than the session's own word on purpose: half the confidence step, its own counters, never refreshes
    last_verified_at (watching a session use a memory is not checking the memory is still true), and never
    retires anything on its own; a memory judged bad enough is flagged for a person instead. `delivery`
    identifies the (session, time) so the same delivery cannot be counted twice."""
    outcome = JUDGE_VERDICTS.get(verdict)
    mid = resolve_id(mid)
    l = get_lesson(mid)
    seen = [x for x in str(l.get("judged") or "").split(",") if x]
    if delivery in seen:
        events.note(id=mid[:8], verdict=verdict, skipped="already_judged")
        return l
    fields = {"judged": ",".join((seen + [delivery])[-50:])}
    if outcome:
        conf = max(0.0, min(1.0, l["confidence"] + JUDGE_WEIGHT * DELTA[outcome]))
        fields.update(confidence=conf, judge_helped=int(l.get("judge_helped") or 0) + 1)
    elif verdict == "wrong_memory":
        fields["judge_misfit"] = int(l.get("judge_misfit") or 0) + 1
    elif verdict == "checked":           # the session ran this memory's CHECK command after it was delivered
        fields["judge_checked"] = int(l.get("judge_checked") or 0) + 1
    elif verdict == "contradicted":
        fields.update(judge_contradicted=int(l.get("judge_contradicted") or 0) + 1,
                      needs_review=f"judge saw a session act against it ({delivery}); check whether it is still true")
    events.note(id=mid[:8], verdict=verdict, outcome=outcome, kind=l["kind"], scope=l["scope"],
                conf_before=round(l["confidence"], 2), conf_after=round(fields.get("confidence", l["confidence"]), 2))
    return patch(mid, **fields)


DELIVERY_MODES = ("before", "after")
LOADS = ("always", "index")


def delivery_fields(on: list[str] | None, mode: str | None, load: str | None) -> dict:
    """Validated `on` / `on_mode` / `load` for a memory (see hooks/action_rules.py). Raises ValueError."""
    out = {}
    if on is not None:
        pats = [p.strip() for p in on if p and p.strip()]
        for p in pats:
            kind, _, pat = p.partition(":")
            if kind not in ("bash", "cmd", "edit") or not pat:
                raise ValueError(f"pattern {p!r}: use cmd:<regex>, bash:<regex>, edit:repo:<name> or edit:<regex>")
            if not pat.startswith("repo:"):
                re.compile(pat)
        out["on"] = pats
        out["on_mode"] = (mode or "after") if pats else ""
    if mode is not None and on is None:
        out["on_mode"] = mode
    if out.get("on_mode") and out["on_mode"] not in DELIVERY_MODES:
        raise ValueError(f"mode must be one of {DELIVERY_MODES}")
    if load:
        if load not in LOADS:
            raise ValueError(f"load must be one of {LOADS}")
        out["load"] = load
    return out


def do_supersede(mid: str, rule: str, trigger: str | None, reason: str, verify: str | None,
                 kind: str | None = None, scope: str | None = None, provenance: str | None = None,
                 wrong_prior: str | None = None, category: str | None = None, ages: str | None = None,
                 breaks_when: str | None = None, said: str | None = None) -> dict:
    # Follow a replaced memory to the one that carries it now. Superseding the old id again forked it: on 2026-09-17 three
    # memories whose WHEN had just been rewritten were superseded by their old ids and ended up with two active copies.
    mid = current_version(resolve_id(mid))
    old = get_lesson(mid)
    new_kind = kind or old["kind"]
    evidence = ((old["evidence"] or "") + f"\nSuperseded {mid}: {reason}").strip()
    fresh = do_record(new_kind, trigger or old["trigger"], rule, evidence, scope or old["scope"], old["tags"] or [],
                      verify if verify is not None else (old["verify"] or ""), force=True,
                      expires_at=old["expires_at"] if new_kind == "note" else None,
                      provenance=provenance or old["provenance"],
                      wrong_prior=wrong_prior if wrong_prior is not None else (old["wrong_prior"] or ""),
                      category=category or old["category"], ages=ages or old.get("ages"),
                      ages_source="session" if ages else (old.get("ages_source") or "unknown") if old.get("ages") else "kind",
                      breaks_when=breaks_when if breaks_when is not None else (old.get("breaks_when") or ""),
                      said=said if said is not None else (old.get("said") or ""))
    # A replacement keeps what the old version earned from feedback (never below the starting value): folding a
    # session's "worth adding" note into d79a1666 on 2026-09-10 otherwise reset its 0.80 to 0.50. Recalls and the
    # unused/judge counters carry too: on 2026-09-13 five supersedes kept helped but dropped recalls, and the store's
    # feedback rate rose from 65% to 70% with no new report.
    carry = {k: old.get(k) for k in ("times_recalled", "times_helped", "times_contradicted", "times_unused",
                                     "judge_helped", "judge_noise", "judge_contradicted", "judge_misfit", "judge_checked",
                                     "last_verified_at", "pinned", "on", "on_mode", "load", "skill")
             if old.get(k)}
    carry["confidence"] = max(START_CONF, float(old.get("confidence") or START_CONF))
    fresh = patch(fresh["id"], **carry)
    patch(mid, status="superseded", superseded_by=fresh["id"])
    events.note(old_id=mid[:8], new_id=fresh["id"][:8], kind_before=old["kind"], kind_after=new_kind,
                scope_before=old["scope"], scope_after=fresh["scope"])
    return fresh


def do_review() -> dict:
    active = all_lessons(status="active")
    seen, duplicates = set(), []
    for l in active:
        if l["kind"] == "note":      # notes are time-scoped and expire; "duplicate" means nothing here
            continue
        # The sweep reports what a human should look at, so it keeps the refusal threshold rather than the
        # hint one: at NEAR_SCORE it would list 21 pairs of which at most two are really duplicates.
        for d in near_duplicates(l["kind"], l["trigger"], l["rule"], exclude=l["id"],
                                 threshold=DUPLICATE_SCORE):
            key = tuple(sorted((l["id"], d["id"])))
            if key not in seen:
                seen.add(key)
                duplicates.append({"a": key[0], "b": key[1], "score": round(d.get("score") or 0, 2)})
    proposed = all_lessons(status="proposed")
    return {
        "total_active": len(active),
        "by_kind": {k: sum(1 for l in active if l["kind"] == k) for k in KINDS},
        "by_scope": {s: sum(1 for l in active if l["scope"] == s) for s in sorted({l["scope"] for l in active})},
        "by_provenance": {p: sum(1 for l in active if (l["provenance"] or "").split(":")[0] == p) for p in PROVENANCE},
        "awaiting_approval": [{"id": l["id"], "kind": l["kind"], "trigger": l["trigger"]} for l in proposed],
        "duplicates": duplicates,
        "inferred": [{"id": l["id"], "rule": l["rule"][:80]} for l in active
                     if (l["provenance"] or "") == "inferred" and l["kind"] in ("fact", "lesson")],
        "low_confidence": [{"id": l["id"], "confidence": l["confidence"], "rule": l["rule"][:80]}
                           for l in active if l["confidence"] < 0.35],
        "never_recalled": [{"id": l["id"], "created_at": l["created_at"], "rule": l["rule"][:80]}
                           for l in active if l["times_recalled"] == 0 and (days_ago(l["created_at"]) or 0) >= STALE_DAYS],
        "stale_facts": [{"id": l["id"], "last_verified_at": l["last_verified_at"], "rule": l["rule"][:80]}
                        for l in active if l["kind"] == "fact" and (days_ago(l["last_verified_at"]) or 0) >= UNVERIFIED_WARN_DAYS],
        "live_notes": [{"id": l["id"], "scope": l["scope"], "expires_at": l["expires_at"]}
                       for l in active if l["kind"] == "note"],
    }


CONTRADICTED_AT = re.compile(r"\[contradicted (\d{4}-\d{2}-\d{2})")


def do_cleanup_worklist(days: int = 8, cap: int = 10) -> dict:
    """What the weekly memory cleanup routine should look at, bounded so a model only ever reads a short list.

    Replaces the daily review (disabled 2026-09-28: ~1-1.5M Opus tokens a run, mostly spent reading every chat). Each
    list is something a script can find and only a judgement can fix: near duplicates, memories a session contradicted
    this week and nobody superseded, low confidence, facts not verified for weeks, and leftovers in retired scopes.
    Counts are full; each list is capped."""
    review = do_review()
    active = {l["id"]: l for l in all_lessons(status="active")}
    since = (now_dt() - dt.timedelta(days=days)).date().isoformat()
    brief = lambda l, **kw: {"id": l["id"][:8], "kind": l["kind"], "scope": l["scope"],  # noqa: E731
                             "trigger": " ".join((l.get("trigger") or "").split())[:160], **kw}
    contradicted = []
    for l in active.values():
        dates = CONTRADICTED_AT.findall(l.get("evidence") or "")
        if dates and max(dates) >= since:
            note = (l.get("evidence") or "").rsplit("[contradicted", 1)[-1][:300]
            contradicted.append(brief(l, confidence=l["confidence"], report="[contradicted" + note))
    out = {
        "duplicates": review["duplicates"],
        "contradicted_recently": contradicted,
        "low_confidence": [brief(active[x["id"]], confidence=x["confidence"]) for x in review["low_confidence"]
                           if x["id"] in active],
        "stale_facts": [brief(active[x["id"]], last_verified_at=x["last_verified_at"]) for x in review["stale_facts"]
                        if x["id"] in active],
        "retired_scope_leftovers": [brief(l) for l in active.values() if canonical_scope(l["scope"]) in RETIRED_SCOPES],
        "awaiting_approval": review["awaiting_approval"],
    }
    counts = {k: len(v) for k, v in out.items()}
    out = {k: v[:cap] for k, v in out.items()}
    out["counts"] = counts
    out["total_active"] = review["total_active"]
    return out


def do_gc(dry_run: bool = False) -> dict:
    """Retire and then delete memory that has gone stale, so the store shrinks as well as grows."""
    acts = {"expired_notes_deleted": [], "purged": [], "facts_marked_stale": [], "facts_retired": [],
            "never_recalled_retired": []}
    for l in all_lessons(status="any", limit=5000, include_hidden=True):   # stored personal memories still age out
        kind, status, mid = l["kind"], l["status"], l["id"]
        if status == "archived":          # archived means kept: never expired, retired or purged
            continue
        label = f"{kind}:{(l['rule'] or '')[:60]}"
        touched = days_ago(l.get("updated_at") or l["created_at"]) or 0
        since_verified = days_ago(l["last_verified_at"]) or 0
        age = days_ago(l["created_at"]) or 0

        if kind == "note":
            past_expiry = days_ago(l["expires_at"]) if l.get("expires_at") else None
            if past_expiry is None:
                continue
            if past_expiry >= 0 and status == "active" and not dry_run:
                patch(mid, status="expired")
            if past_expiry >= NOTE_GRACE_DAYS:
                acts["expired_notes_deleted"].append(label)
                if not dry_run:
                    memory.delete(mid)
            continue

        if status in ("retired", "superseded", "rejected") and touched >= PURGE_AFTER_DAYS:
            acts["purged"].append(f"{status} {label}")
            if not dry_run:
                memory.delete(mid)
            continue

        if status not in ("active", "stale"):
            continue

        if kind == "fact":
            if since_verified >= FACT_RETIRE_DAYS:
                acts["facts_retired"].append(label)
                if not dry_run:
                    patch(mid, status="retired",
                          evidence=((l["evidence"] or "") + f"\n[retired {now()[:10]}] unconfirmed for "
                                    f"{since_verified}d; re-record it if it is still true").strip())
                continue
            if status == "active" and since_verified >= FACT_STALE_DAYS:
                acts["facts_marked_stale"].append(label)
                if not dry_run:
                    patch(mid, status="stale")
                continue

        # Preferences are standing instructions: never recalled does not mean wrong.
        if (status == "active" and kind in ("lesson", "finding", "fact", "reference", "procedure")
                and l["times_recalled"] == 0 and age >= NEVER_RECALLED_DAYS):
            acts["never_recalled_retired"].append(label)
            if not dry_run:
                patch(mid, status="retired",
                      evidence=((l["evidence"] or "") + f"\n[retired {now()[:10]}] never recalled in {age}d").strip())
    acts["total_actions"] = sum(len(v) for v in acts.values() if isinstance(v, list))
    acts["dry_run"] = dry_run
    events.note(gc_total=acts["total_actions"], gc_dry_run=dry_run,
                **{f"gc_{k}": len(v) for k, v in acts.items() if isinstance(v, list) and v})
    return acts


# ---- MCP tools ---------------------------------------------------------------
mcp = MCPServer("lessons")


LONG_ARGS = {"situation", "trigger", "rule", "evidence", "text", "note", "reason", "wrong_prior", "why", "said"}


def tool_args(a: tuple, kw: dict) -> dict:
    """Scalars verbatim; free text as preview + length + hash so a log line never carries a whole memory."""
    out = {}
    for k, v in kw.items():
        if k in LONG_ARGS and isinstance(v, str):
            out.update(events.text_fields(k, v))
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v if not isinstance(v, str) else v[:200]
        elif isinstance(v, list):
            out[k] = f"list[{len(v)}]"
    if a:
        out["positional_args"] = len(a)
    return out


def safe(fn):
    """Return errors as tool text so the model can react, instead of the SDK's opaque failure. Also the
    one place every tool passes through, so it is where each call becomes one event."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with events.span(f"tool.{fn.__name__}", **tool_args(a, kw)):
            try:
                out = fn(*a, **kw)
            except Exception as e:  # noqa: BLE001
                log.exception("tool %s failed", fn.__name__)
                events.note(error=f"{type(e).__name__}: {e}"[:500])
                return f"Error: {e}"
            if isinstance(out, str):
                events.note(result_chars=len(out), result_tok_est=len(out) // 4,
                            error=out[:300] if out.startswith("Error:") else None)
            return out
    return wrapper


@mcp.tool()
@safe
def lessons_recall(situation: str, scope: str = "global", limit: int = 8, kind: str | None = None,
                   archived: bool = False) -> str:
    """Search memories from past sessions relevant to what you are about to do. Call this BEFORE
    non-trivial work: releases, build config, migrations, risky refactors, or anything resembling a task
    done before. Describe the situation in plain words. scope is the comma-separated list shown at session
    start (e.g. repo:mobile-app,org:wywallet); global memories are always included. Scope follows the
    PROJECT you are working on, not the directory the session opened in: if the task is in another repo,
    pass that repo's scope. Pass scope="all" to search every project at once, which is the right move when
    you do not know where a memory would have been filed. kind narrows to note, lesson, preference, fact,
    procedure, or reference. Results are guidance from the past, not current
    truth, and anything marked INFERRED was never checked against a source. archived=true searches ONLY the
    archive: memories set aside with lesson_archive, kept on disk but never shown by default; use it when you
    are specifically looking for something that was archived."""
    scopes = parse_scopes(scope)
    if archived:
        # The selector's index holds active memories only, so the archive is searched by similarity alone. A
        # low floor: whoever asks for the archive is looking for something specific and wants near misses too.
        hits = cosine_recall(situation, scopes, limit, kind, min_score=0.3, count=False, status="archived")
        if not hits:
            return f"No archived memories match: {situation}"
        return f"{len(hits)} ARCHIVED memory(ies) for: {situation}\n\n" + "\n\n".join(fmt(h) for h in hits)
    hits = do_recall(situation, scopes, limit, kind)
    if not hits:
        return f"No memories match: {situation}\n(scopes {', '.join(scopes)}{', kind ' + kind if kind else ''})"
    body = "\n\n".join(fmt(h) for h in hits)
    return f"{len(hits)} memory(ies) relevant to: {situation}\n\n{GUIDANCE}\n\n{body}"


@mcp.tool()
@safe
def lesson_record(trigger: str, rule: str, evidence: str, kind: str = "lesson", scope: str = "global",
                  tags: list[str] | None = None, verify: str = "", provenance: str = "observed",
                  wrong_prior: str = "", force: bool = False, on: list[str] | None = None, on_mode: str = "after",
                  load: str = "", category: str = "", ages: str = "", breaks_when: str = "", said: str = "") -> str:
    """Store a durable memory.

    Choosing kind, hardest call first. THE TEST FOR `lesson` vs `finding`: would this still change what I
    do in a repo I have never seen? A lesson is a correction to how I work and travels anywhere ("do not
    report mocked-tool evals as verified"). A finding is how one system actually behaves, learned by
    investigation, and means nothing outside the code it describes ("check_integration returns the same
    output for not-supported and not-mounted"). A bug you found is a finding, not a lesson, however much
    it felt like something breaking. When in doubt it is a finding: findings are uncapped and cost
    nothing until recalled, lessons are read at the top of every session in the scope.

    kind: lesson (a corrective rule that holds anywhere), finding (how a system behaves; recall only),
    preference (how the user wants me to work), fact (environment or project truth as of now), procedure
    (non-obvious steps that worked), reference (a skill, path or URL and when to reach for it).
    Short-lived context goes to note_record instead.

    trigger = the situation, phrased so a future session can match it; rule = the content, OPENING with its one-
    sentence instruction or finding (what to do / what is true), detail after: the selector index and the fallback
    shortlist show only a rule's first 120-300 chars; evidence = the concrete instance. scope is ONE level: repo:<name>, org:<name> (speechify, wywallet, side-projects), or
    global for how to work anywhere / facts about this machine. Choose it by the project the memory is
    ABOUT, not by the directory this session started in; a comma list is accepted and the most specific
    entry wins.

    said = Artem's exact words this memory rests on, copied verbatim, never paraphrased; it is stored and shown
    beside the rule wherever the memory is delivered. Leave it empty when he said nothing (a finding you
    measured). The rule claims exactly what those words support, no more and no less: "always", "never" and
    corrections of how you work stay general; words about one task ("these changes", "this PR", "this time")
    describe how to do that kind of task when it comes up, not a default that replaces what he asks for later.
    Do not add exceptions, limits or conditions he did not state.

    provenance is required to be honest: `verified:<doc URL or command>` when checked against a source in
    this session, `observed` when it is something that happened here, `inferred` when it is reasoning that
    was never checked. wrong_prior is the claim that turned out to be wrong, when this lesson comes from a
    correction: recording it is what stops a future session re-deriving and defending it. verify = how to
    check a fact is still true. If something similar exists the call returns the matches instead of
    writing; pass force=true, or use lesson_supersede to replace.

    WHEN IT IS SHOWN. A rule about one action should arrive at that action, not in every session start:
    on=["cmd:\\bgit push\\b"] (a command the Bash call runs; quoted text and heredocs are ignored),
    on=["bash:EXTERNAL_QUERY"] (anywhere in the Bash text, quotes included) or on=["edit:repo:platform"] (first edit
    in that repo),
    with on_mode "before" (the call is stopped once and the rule shown; for things that must happen first) or
    "after" (shown beside the result). load="index" keeps a rule out of the start block except as one line.

    category = work (any occupation or client work, in any field, and how the user wants me to work), project (a side
    project or hobby build: how to do something, just not the job), or personal (the user's private life: family,
    health, own money, home, whereabouts, beliefs, feelings, tastes unrelated to work). Decide by what the memory is
    ABOUT: a lawyer's deadline rule is work; "no deploys Friday" is work even when the reason is a family event, so
    record that and leave the family event out. Left empty, it follows the scope: project for side-project scopes
    (scopes.json `categories`), work otherwise. Personal is refused while personal memories are off (the default).
    Never record credentials, identity documents or special categories (health, religion, politics, sexuality)
    under any category.

    """ + AGES_RUBRIC + """
    Left empty, `ages` follows the kind (fact -> snapshot, finding/procedure/reference -> source-bound, lesson/
    preference -> durable), which is wrong about a third of the time: answer it yourself."""
    extra = delivery_fields(on, on_mode if on else None, load or None) if (on or load) else {}
    try:
        res = do_record(kind, trigger, rule, evidence, scope, tags or [], verify, force,
                        provenance=provenance, wrong_prior=wrong_prior, category=category,
                        ages=ages or None, breaks_when=breaks_when, said=said)
    except PersonalOff as e:
        return str(e)
    if not isinstance(res, list) and extra:
        res = patch(res["id"], **extra)
    if isinstance(res, list):
        return ("Not written: similar active memory(ies) exist. Use lesson_supersede on one of them, "
                "lesson_feedback if it is simply still valid, or force=true if this is genuinely different.\n\n"
                + "\n\n".join(fmt(d) for d in res))
    tail = ""
    if not ages:
        tail = (f"\n\nAges as `{res['ages']}` (from the kind, not from you). If that is wrong, set it with "
                f"lesson_classify(id, ages, breaks_when): {RECHECK_DAYS.get(res['ages']) or 'never'}"
                f" days of not being confirmed is when it starts arriving with a re-check warning.")
    problems = [p for p in (when_problem(trigger), rule_problem(rule, res["kind"])) if p] if res["kind"] != "note" else []
    if problems:
        tail += ("\n\nFix before moving on (lesson_supersede with the same content): " + "; ".join(problems) + ".")
    tail += near_block(res.get("near") or [])
    return f"Recorded {res['id']} ({res['kind']}, scope {res['scope']}, {prov_label(res)}).\n\n{fmt(res)}{tail}"


def near_block(near: list[dict]) -> str:
    """The stored memories a new one is close to, in full, with what to do about them. do_record used to set
    `near` and lesson_record never showed it, so the writer never saw it: on 2026-09-27 a tools-only QC rule was
    saved beside three older "read images yourself" rules it named as near, and they stayed until the next day's
    review. Replayed 2026-09-28 on 30 real saves: shown like this, the writer caught 8 of the 10 that needed
    changing and changed 1 of 64 that did not; of its rewrites, one dropped still-valid detail and one added a
    number neither memory had, hence the last sentence."""
    shown = []
    for n in near:
        try:
            l = get_lesson(resolve_id(n["id"]))
        except ValueError:
            continue
        shown.append(fmt({**l, "score": n.get("score")}, brief=True))
    if not shown:
        return ""
    return ("\n\nSimilar memories already stored. Read each one: if your new memory changes, narrows or contradicts "
            "it, supersede it now (lesson_supersede) so the two do not disagree; if it says the same thing, fold one "
            "into the other; otherwise leave it. A rewrite keeps every line of the old memory that is still true and "
            "adds nothing that neither memory says.\n\n" + "\n\n".join(shown))


@mcp.tool()
@safe
def note_record(scope: str, text: str = "", constraints: list[str] | None = None,
                decisions: list[str] | None = None, artifacts: list[str] | None = None,
                next_step: str = "", ttl_days: int = NOTE_TTL_DAYS, tags: list[str] | None = None,
                category: str = "") -> str:
    """Short-term memory for the next session in this scope. Write one at the end of any substantial piece
    of work, and whenever the user says 'remember for tomorrow'.

    constraints = instructions still in force ("read-only on prod", "don't touch X until confirmed", "use
    the checkout at /Projects/speechify/agents/platform/1"), the thing compaction loses first.
    decisions = choices made and why, one line each. artifacts = branch, PR, files written, where output
    landed. next_step = the concrete next action.

    Shown at the next session start in this scope as today / yesterday, then expires (default 3 days).
    Secrets are redacted before storage. Promote with lesson_promote if it turns out to be durable.
    category is work, project or personal, as for lesson_record; personal is refused while personal memories are off."""
    try:
        l = do_note(text, primary_scope(parse_scopes(scope)), ttl_days, tags or [], constraints, decisions,
                    artifacts, next_step, category=category)
    except PersonalOff as e:
        return str(e)
    return f"Noted {l['id']} in {l['scope']}, expires {str(l['expires_at'])[:10]}.\n\n{fmt(l)}"


@mcp.tool()
@safe
def lesson_promote(id: str, kind: str, trigger: str, rule: str | None = None, scope: str | None = None,
                   verify: str = "", provenance: str = "observed", reason: str = "", category: str | None = None) -> str:
    """Turn a short-term note (or any memory) into a durable one: a note that keeps mattering becomes a
    fact or lesson. Give it a proper situation trigger and honest provenance. The original is superseded.
    category (work, project, personal) defaults to the original's."""
    if kind not in KINDS or kind == "note":
        raise ValueError("kind must be one of: " + ", ".join(k for k in KINDS if k != "note"))
    old = get_lesson(id)
    try:
        l = do_supersede(id, rule or old["rule"], trigger, reason or f"promoted from {old['kind']}", verify,
                         kind=kind, scope=scope, provenance=provenance, category=category)
    except PersonalOff as e:
        return str(e)
    return f"Promoted {id} to {l['id']} ({l['kind']}, scope {l['scope']}).\n\n{fmt(l)}"


@mcp.tool()
@safe
def lessons_get(ids: list[str] | str) -> str:
    """Fetch memories in full by id (8-character prefixes are fine), e.g. the ones you picked from the memory index
    sent while the selector is down. A superseded id returns its current version."""
    wanted = [i.strip() for i in (ids.split(",") if isinstance(ids, str) else ids) if i and i.strip()][:20]
    out = []
    for i in wanted:
        try:
            l = get_lesson(current_version(resolve_id(i)))
        except ValueError as e:
            out.append(f"{i}: {e}")
            continue
        if not domain_filter([l]):
            out.append(f"{i}: belongs to another domain; not shown in this session")
            continue
        memory.update(l["id"], metadata={"times_recalled": int(l.get("times_recalled") or 0) + 1})
        out.append(fmt(l))
    events.note(n=len(wanted), ids=[w[:8] for w in wanted])
    return "\n\n".join(out) + (f"\n\n{PRECEDENCE}\n\nThen report with lesson_feedback: helped, confirmed, contradicted "
                                "or not_used, passing your session id as `session`." if out else "")


@mcp.tool()
@safe
def lesson_delivery(id: str, on: list[str] | None = None, mode: str = "after", load: str = "") -> str:
    """Change WHEN a memory is shown, without changing what it says.
    on: action patterns (cmd:<regex> for a command the call runs, bash:<regex> for any text in the Bash call,
    edit:repo:<name> for the first edit in a repo, edit:<regex> for
    a path); the memory then leaves the session-start block and arrives at that action. on=[] clears them.
    mode: "before" stops the call once and shows the rule (for what must happen first), "after" shows it beside
    the call's result. load: "index" shows it at session start as one line instead of in full, "always" in full."""
    mid = current_version(resolve_id(id))
    fields = delivery_fields(on, mode if on is not None else None, load or None)
    if not fields:
        raise ValueError("nothing to change: pass on and/or load")
    l = patch(mid, **fields)
    events.note(id=mid[:8], on=l.get("on"), on_mode=l.get("on_mode"), load=l.get("load"))
    where = (f"at {', '.join(l['on'])} ({l.get('on_mode') or 'after'})" if l.get("on") else "at session start")
    return f"{mid[:8]}: shown {where}" + (", as one line" if l.get("load") == "index" and not l.get("on") else "") + "."


@mcp.tool()
@safe
def lesson_classify(id: str, ages: str = "", breaks_when: str = "", when_ok: bool = False) -> str:
    """Change a memory's metadata in place: its text, id, feedback and history stay as they are.
    ages: durable | source-bound | snapshot | historical (see lesson_record for the rubric). breaks_when: in words, what
    would make it false. when_ok=true: its WHEN was flagged by the hygiene check but reads fine as a situation, so do not
    flag it again until the WHEN changes. To change what a memory says, use lesson_supersede."""
    mid = current_version(resolve_id(id))
    fields = {}
    if (ages or "").strip():
        fields["ages"] = ages_of("", ages)
        fields["ages_source"] = "review"
    if breaks_when.strip():
        fields["breaks_when"] = breaks_when.strip()[:400]
    if when_ok:
        fields["when_ok"] = when_hash(get_lesson(mid).get("trigger"))
    if not fields:
        raise ValueError(f"nothing to change: pass ages ({', '.join(AGES)}), breaks_when or when_ok")
    cls = fields.get("ages")
    l = patch(mid, **fields)
    events.note(id=mid[:8], ages=cls, when_ok=bool(when_ok) or None)
    return (f"{mid[:8]}: ages {l.get('ages') or 'unset'}" + (f", breaks when {l['breaks_when']}" if l.get("breaks_when") else "")
            + (", WHEN accepted" if when_ok else "") + ".")


# Stop-hook check-in asks: 8-char id -> (session, account, time). A session started before `session` existed on
# this tool never passes it (its tool list is loaded at start), so on 2026-09-10 all 14 answers from three other
# sessions arrived with no account. The hook knows who it asked; this ties the answer back without the model.
_EXPECT: dict[str, tuple[str, str, float]] = {}


@mcp.tool()
@safe
def lesson_feedback(id: str, outcome: str, note: str = "", source: str = "", session: str = "") -> str:
    """Report on a memory you were given (at session start, by the prompt hook, or by lessons_recall):
    confirmed (checked, still true), helped (applied and it was right), contradicted (wrong or no longer true),
    noise (useless in general), not_used (did not fit this task or you never acted on it; no penalty). confirmed/helped refresh its
    verification date; contradictions lower confidence and eventually retire it. Pass source (a doc URL or
    the command you ran) to upgrade an `inferred` memory to verified: nothing else can promote it. For a
    contradicted fact, follow up with lesson_supersede carrying the new value. Pass session (your session id,
    printed at session start) so the report records which Claude account it came from: tools and config differ
    between accounts, and a contradiction may hold only in one. note is appended to the memory's evidence and
    synced to every machine: say only what the memory did in this task ("stopped an unverified count", "wrong:
    the flag was renamed"), not what the task was about. Leave out personal specifics (places, trips, people,
    health, money, whereabouts): 2026-09-29 a note carried Artem's flight search into a work rule."""
    exp = _EXPECT.get((id or "")[:8])
    exp = exp if exp and time.time() - exp[2] < 3600 else None
    if not session and exp:
        session = exp[0]
        events.note(session_from="check-in")
    account = (presence.get(session) or {}).get("account", "") if session else ""
    if not account and exp and locks.same_session(exp[0], session):
        account = exp[1]
    events.note(session=session[:12] or None)
    l = do_feedback(id, outcome, note, source, account)
    tail = " (auto-retired: wrong more often than right)." if l["status"] == "retired" else "."
    hint = ("\nIf the world changed rather than the memory being wrong, lesson_supersede it with the new value."
            if outcome == "contradicted" and l["status"] != "retired" else "")
    return f"{l['id']}: confidence now {l['confidence']:.2f}, {prov_label(l)}, status {l['status']}{tail}{hint}"


@mcp.tool()
@safe
def lesson_supersede(id: str, rule: str, trigger: str | None = None, reason: str = "",
                     verify: str | None = None, scope: str | None = None, provenance: str | None = None,
                     wrong_prior: str | None = None, category: str | None = None, ages: str | None = None,
                     breaks_when: str | None = None, said: str | None = None) -> str:
    """Replace a memory with a corrected one, keeping history. Use when the world moved on (a fact changed,
    a tool was upgraded), the old wording was wrong, or the scope was too broad. When the old content was
    an inference that turned out wrong, pass it as wrong_prior on the replacement. category (work, project,
    personal) defaults to the old memory's; personal is refused while personal memories are off. said (Artem's
    verbatim words, see lesson_record) is kept from the old memory unless you pass it; add his new words to it
    when a correction of his is what the replacement records."""
    try:
        l = do_supersede(id, rule, trigger, reason, verify, scope=scope, provenance=provenance,
                         wrong_prior=wrong_prior, category=category, ages=ages, breaks_when=breaks_when, said=said)
    except PersonalOff as e:
        return str(e)
    return f"Superseded {id} with {l['id']}.\n\n{fmt(l)}"


@mcp.tool()
@safe
def lesson_pin(id: str, pinned: bool = True) -> str:
    """Pin a memory so it is the first thing every session in its scope reads, uncapped. Only for rules Artem
    has said must always come first; pinning is not a way to make a memory louder."""
    full = next((l["id"] for l in all_lessons(None, None, None) if l["id"].startswith(id)), None)
    if not full:
        return f"Error: no memory with id {id}"
    l = patch(full, pinned=bool(pinned))
    events.note(id=full[:8], pinned=bool(pinned))
    return f"{'Pinned' if pinned else 'Unpinned'} {full[:8]}: {l.get('trigger', '')[:100]}"


@mcp.tool()
@safe
def lessons_list(scope: str | None = None, status: str = "active", kind: str | None = None, limit: int = 100) -> str:
    """List stored memories, optionally filtered by scope list (repo:x,org:y; global always included),
    kind, and status (active, proposed, archived, retired, superseded, expired, rejected, any)."""
    rows = domain_filter(all_lessons(parse_scopes(scope) if scope else None, status, kind, limit))
    rows.sort(key=lambda l: (l["kind"], l["scope"], -l["confidence"]))
    return "\n\n".join(fmt(l) for l in rows) if rows else "No memories stored."


@mcp.tool()
@safe
def lessons_proposed(limit: int = 50) -> str:
    """List memories waiting for approval (written by the offline miner, never injected until approved).
    Review them with the user, then lesson_approve or lesson_reject each."""
    rows = all_lessons(status="proposed", limit=limit)
    return "\n\n".join(fmt(l) for l in rows) if rows else "Nothing awaiting approval."


@mcp.tool()
@safe
def lesson_approve(id: str, rule: str | None = None, trigger: str | None = None) -> str:
    """Approve a proposed memory so it starts being recalled and injected. Optionally correct its wording
    in the same call."""
    fields = {"status": "active"}
    if rule:
        fields["rule"] = rule
    if trigger:
        fields["trigger"] = trigger
    l = patch(id, **fields)
    return f"Approved {l['id']}.\n\n{fmt(l)}"


@mcp.tool()
@safe
def lesson_reject(id: str, why: str = "") -> str:
    """Reject a memory: a proposed one that should not be kept, or a duplicate. It stays (with the reason in its
    evidence) but is never recalled. Accepts the 8-char id like every other tool."""
    mid = resolve_id(id)
    l = get_lesson(mid, include_hidden=True)
    patch(mid, status="rejected", evidence=((l["evidence"] or "") + f"\n[rejected {now()[:10]}] {why}").strip())
    return f"Rejected {mid}. {why}"


@mcp.tool()
@safe
def lesson_archive(id: str, why: str = "") -> str:
    """Archive a memory: it stays on disk for good (gc never deletes it) but leaves everything a session sees by
    default: session start, prompt injection, the picker index and normal recall. Use it for something that no
    longer applies but is worth keeping (a finished project's findings, an old decision, a merged duplicate).
    Find archived memories with lessons_recall(..., archived=true) or lessons_list(status="archived"); bring one
    back with lesson_unarchive. Wrong or harmful memories should be rejected or superseded instead."""
    mid = resolve_id(id)
    l = get_lesson(mid, include_hidden=True)
    if l["status"] == "archived":
        return f"{mid[:8]} is already archived."
    patch(mid, status="archived", archived_from=l["status"],
          evidence=((l["evidence"] or "") + f"\n[archived {now()[:10]}] {why}").strip())
    return f"Archived {mid}. {why}"


@mcp.tool()
@safe
def lesson_unarchive(id: str, why: str = "") -> str:
    """Bring an archived memory back into normal use (active again, shown and recalled as before)."""
    mid = resolve_id(id)
    l = get_lesson(mid, include_hidden=True)
    if l["status"] != "archived":
        return f"{mid[:8]} is not archived (status {l['status']})."
    patch(mid, status="active", evidence=((l["evidence"] or "") + f"\n[unarchived {now()[:10]}] {why}").strip())
    return f"Unarchived {mid}: active again. {why}"


@mcp.tool()
@safe
def lessons_gc(dry_run: bool = True) -> str:
    """Retire and delete memory that has gone stale. Expired notes are deleted after a 3-day grace;
    retired, superseded and rejected records after 30 days (archived ones are kept for good); a fact nobody
    has confirmed for 60 days stops
    being served and is retired at 90; a lesson, fact or reference never recalled in 120 days is retired.
    Preferences are never retired for disuse. Runs itself once a day at session start; call it with
    dry_run=true to see what would go, false to apply."""
    return json.dumps(do_gc(dry_run), indent=2)


@mcp.tool()
@safe
def lessons_review() -> str:
    """Consolidation report: counts by kind, scope and provenance, memories awaiting approval,
    near-duplicates, inferred facts and lessons that still need verifying, low confidence, never recalled,
    stale facts, and live notes. Run weekly; approve, merge with lesson_supersede, confirm with
    lesson_feedback, promote notes, or retire what it finds."""
    return json.dumps(do_review(), indent=2)


# ---- weekly review (config/memory-review.md) -----------------------------------
# A scheduled Claude session reviews the store a batch at a time: Sonnet subagents read each memory and propose small
# edits, an Opus subagent checks every proposal, the session applies what passed. Dry run 2026-10-13 over all 503
# memories: 126 proposals; an Opus audit of 31 found 16 correct, 12 right problem but a rewrite that dropped true detail,
# 3 wrong or harmful (both sampled archives wrong). Hence edits instead of rewrites and the Opus check before applying.
# Which memories are due: never reviewed, or changed (a new record, new feedback) since their last review. The state
# is a small file next to the logs, keyed by 8-char id.
REVIEW_STATE = os.path.join(events.LOG_DIR, "review-state.json")
FEEDBACK_AT = re.compile(r"\[(?:helped|confirmed|contradicted|noise|not_used) (\d{4}-\d{2}-\d{2})")


def review_state() -> dict:
    try:
        with open(REVIEW_STATE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"reviewed": {}, "batches": {}}


def save_review_state(st: dict) -> None:
    tmp = REVIEW_STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh)
    os.replace(tmp, REVIEW_STATE)


def changed_at(l: dict) -> str:
    """When this memory last changed in a way a reviewer should see: written (a supersede writes a new record) or
    given feedback. Recall counters do not count."""
    dates = [(l.get("created_at") or "")[:10]] + FEEDBACK_AT.findall(l.get("evidence") or "")
    return max(d for d in dates if d) if any(dates) else ""


def select_review(rows: list[dict], reviewed: dict, cap: int) -> tuple[list[dict], int]:
    """(the batch, how many are due in all): due = never reviewed or changed after its review, newest change first."""
    due = [l for l in rows if l["kind"] != "note" and changed_at(l) > (reviewed.get(l["id"][:8]) or "")]
    due.sort(key=lambda l: changed_at(l), reverse=True)
    return due[:cap], len(due)


def done_this_week(last_run: str | None, today: dt.date) -> bool:
    """Whether a review already finished in today's week (Monday to Sunday, UTC). The scheduled task fires every day
    and only the first run that completes in a week does the work: on 2026-10-19 the Monday run met a memory server
    that had not come back from the Mac's sleep, and a Monday-only schedule would have waited a whole week."""
    try:
        last = dt.date.fromisoformat((last_run or "")[:10])
    except ValueError:
        return False
    return last >= today - dt.timedelta(days=today.weekday())


@mcp.tool()
@safe
def lessons_review_batch(cap: int = 40, weekly: bool = False) -> str:
    """For the weekly memory review only (config/memory-review.md): the next batch of memories to review, each with
    its full text, feedback counts, evidence tail and closest neighbours, plus a batch_id to pass to
    lessons_review_done once the batch is handled. Due = never reviewed, or changed since its last review.
    weekly=true: return count 0 with `not_due` when a review already finished this week (Monday to Sunday)."""
    cap = max(1, min(int(cap), 100))
    st = review_state()
    if weekly and done_this_week(st.get("last_run"), now_dt().date()):
        return json.dumps({"count": 0, "not_due": f"this week's review already finished at {st['last_run']}"})
    batch, total = select_review(all_lessons(status="active"), st.get("reviewed", {}), cap)
    items = []
    for l in batch:
        ev = l.get("evidence") or ""
        near = near_duplicates(l["kind"], l["trigger"], l["rule"], exclude=l["id"], threshold=0.72)[:3]
        items.append({"id": l["id"][:8], "kind": l["kind"], "scope": l["scope"], "category": l.get("category"),
                      "when": l.get("trigger"), "rule": l.get("rule"), "said": l.get("said"),
                      "wrong": l.get("wrong_prior"), "check": l.get("verify"), "provenance": l.get("provenance"),
                      "confidence": l.get("confidence"), "created": (l.get("created_at") or "")[:10],
                      "verified": (l.get("last_verified_at") or "")[:10], "changed": changed_at(l),
                      "feedback": {k: len(re.findall(r"\[" + k + r" \d{4}", ev))
                                   for k in ("helped", "confirmed", "contradicted", "noise", "not_used")},
                      "evidence_tail": ev[-500:],
                      "near": [{"id": d["id"][:8], "score": round(d.get("score") or 0, 2), "scope": d["scope"],
                                "when": (d.get("trigger") or "")[:120]} for d in near]})
    bid = uuid.uuid4().hex[:8]
    st.setdefault("batches", {})[bid] = [i["id"] for i in items]
    st["batches"] = dict(list(st["batches"].items())[-10:])
    save_review_state(st)
    return json.dumps({"batch_id": bid, "due_total": total, "count": len(items), "items": items}, indent=1)


@mcp.tool()
@safe
def lessons_review_done(batch_id: str) -> str:
    """For the weekly memory review only: mark every memory of that batch reviewed now, so the next batch moves on.
    Call it after the batch's changes are applied (or deliberately left alone)."""
    st = review_state()
    ids = st.get("batches", {}).pop(batch_id, None)
    if ids is None:
        return f"unknown batch {batch_id}"
    today = now()[:10]
    for i in ids:
        st.setdefault("reviewed", {})[i] = today
    st["last_run"] = now()
    save_review_state(st)
    events.note(review_done=len(ids))
    return f"marked {len(ids)} memories reviewed ({today})"


# ---- plain HTTP routes (hooks) ------------------------------------------------
# These handlers run on the event loop, so anything slow goes through asyncio.to_thread (which carries the event
# span along). Before that, one 10s selector call on /prompt held up every /lock/check behind it: on 2026-09-10 the
# path guard of a live session gave up after 2.5s and let a Bash command through unchecked.
def startup_selection(scopes: list[str]) -> dict:
    """What session start loads for these scopes: {"pinned": [...], "kinds": {kind: (rows shown, number available)}}.
    Shared by /context and by the outage index, which lists only what a session was not already given."""
    specific = [s for s in scopes if s != "global"]
    # Pinned rules come first in every session, before notes, uncapped and unfiltered: the few Artem has said must
    # be the first thing any session reads ("always verify your claims ... in first place", 2026-09-10).
    pinned = [l for l in all_lessons(None, "active", None) if l.get("pinned") and l["scope"] in scopes + ["global"]]
    pinned_ids = {l["id"] for l in pinned}
    kinds, index, actions = {}, [], 0
    for kind in INJECT_ORDER:
        _, inject, cap = KINDS[kind]
        if not inject:
            continue
        rows = [l for l in all_lessons(scopes, "active", kind) if l["confidence"] >= INJECT_MIN_CONF and l["id"] not in pinned_ids]
        # a rule with `on` arrives at its action instead (hooks/action_rules.py); load=index shows as one line.
        # Except facts about the project the session is in: on 2026-09-14 all 12 facts had become one-line entries
        # and session start carried none, while index lines were opened about 5 times per 100 prompts. A fact is
        # short and is exactly what a session in that repo needs up front.
        def one_line(l):
            return l.get("load") == "index" and not (kind == "fact" and l["scope"] in specific)
        actions += sum(1 for l in rows if l.get("on"))
        index += [l for l in rows if not l.get("on") and one_line(l)]
        rows = [l for l in rows if not l.get("on") and not one_line(l)]
        if kind == "note":
            rows.sort(key=lambda l: l["created_at"] or "", reverse=True)
        else:
            rows.sort(key=lambda l: (specific.index(l["scope"]) if l["scope"] in specific else 99, -l["confidence"]))
        kinds[kind] = (rows[:cap], len(rows))
    index.sort(key=lambda l: (specific.index(l["scope"]) if l["scope"] in specific else 99, -l["confidence"]))
    return {"pinned": pinned, "kinds": kinds, "index": index, "actions": actions}


def _context(request: Request) -> Response:
    # The session-start hook builds the picker agent from the snapshot right after this call, so have one ready.
    cur = _picker_current()
    if not cur or time.time() - float(cur.get("created", 0)) >= PICKER_REFRESH_S:
        try:
            write_caller_index()
        except Exception as e:  # noqa: BLE001  a session start never fails over the picker's snapshot
            events.note(picker_snapshot_error=f"{type(e).__name__}: {e}"[:120])
    scopes = parse_scopes(request.query_params.get("scope", "global"))
    learn_scopes(scopes)
    others = [x for x in known_scopes() if x not in scopes and x != "global"]
    n_find = len(all_lessons(scopes, "active", "finding"))
    head = (f"# Memories from past sessions\n\n"
            f"This session started in `{primary_scope(scopes)}`, so that scope is loaded below. **That is "
            f"where the terminal is, not necessarily what you are working on.** Scope follows the PROJECT, "
            f"not the working directory: if the task is in another repo, use that repo's scope for both "
            f"reading and writing, whatever directory the session was opened in.\n\n"
            f"- `lessons_recall(situation, scope=...)` takes a comma list, e.g. "
            f"`repo:platform,org:speechify`. Pass `scope=\"all\"` to search every project at once.\n"
            f"- `lesson_record` / `note_record` take ONE scope: the project the memory is about. A list is "
            f"accepted and the most specific entry wins.\n"
            + (f"- Other projects in the store: {', '.join(others)}\n" if others else "")
            + (f"- **{n_find} findings for these scopes are stored but deliberately NOT loaded below.** A "
               f"finding is how a specific system actually behaves (a flag's real semantics, a bug, a "
               f"config quirk). It is only useful when you are in that code, so it is not worth context "
               f"until then. Before touching unfamiliar code, or when something behaves in a way you did "
               f"not expect, call `lessons_recall(situation)` and describe what you are doing in plain words. Not doing so "
               f"is how the same bug gets rediscovered.\n" if n_find else "")
            + f"\n{GUIDANCE}\n")
    sections = []
    sel = startup_selection(scopes)
    pinned = sel["pinned"]
    if pinned:
        sections.append("## Always, before anything else\n\n" + "\n\n".join(fmt(l, brief=True) for l in pinned))
    events.note(pinned=len(pinned))
    for kind in INJECT_ORDER:
        if kind not in sel["kinds"]:
            continue
        rows, avail = sel["kinds"][kind]
        if kind == "note":
            title = ("## recent notes (short-term)\n\nAny CONSTRAINTS below were in force when written. "
                     "Treat them as still in force unless the user says otherwise, and say so if you are "
                     "unsure rather than acting.")
        else:
            title = f"## {kind}s"
        if rows:
            sections.append(title + "\n\n" + "\n\n".join(fmt(l, brief=True) for l in rows))
        events.note(**{f"inj_{kind}": len(rows), f"avail_{kind}": avail})
    if sel["index"]:
        sections.append("## Also in memory, one line each\n\nWhen one of these applies to what you are doing, fetch it "
                        "in full with `lessons_get(ids)` before acting.\n\n"
                        + "\n".join(f"* `{l['id'][:8]}` {l['kind']}: {' '.join((l.get('trigger') or '').split())[:120]}"
                                     for l in sel["index"]))
    if sel["actions"]:
        sections.append(f"_{sel['actions']} more rules arrive with the action they are about (a push, a gcloud call, the "
                        f"first edit in a repo): the path guard shows each one once, at that moment._")
    events.note(index_lines=len(sel["index"]) or None, action_rules=sel["actions"] or None)
    events.note(scopes=scopes, findings_not_loaded=n_find)
    if not sections:
        return PlainTextResponse(head + "\nNo stored memories for these scopes yet.\n")
    return PlainTextResponse(head + "\n" + "\n\n".join(sections) + "\n")


# session -> (the outage key, ids already listed to it during that outage)
_OUTAGE_LISTED: dict[str, tuple[str, set]] = {}
# How many candidates the session is shown per prompt while the selector is down. Measured 2026-09-14 on the 40 eval
# cases with required memories: ranked by embeddings, the top 10 hold 33 of 41 required memories, the top 15 hold 35
# (85%, the selector itself finds 34 of 40), top 20 hold 37; a strict 0.68 cut holds 24. The session is a far better
# judge than any threshold, so it gets a short ranked list instead of the whole index (which was capped and cut).
OUTAGE_SHORTLIST = 15
# Every outage block says the server itself is fine. On 2026-09-16 (session 40eb52f1) a session read "Memory selector is
# still down" as the memory server being down and saved Artem's standing instruction into the file-based auto memory.
OUTAGE_SERVER_UP = ("Only the model that picks memories is down: this memory server is answering, so `lesson_record`, "
                    "`lessons_recall` and `lessons_get` work. Record memories there as usual, not in a file-based memory.")


def outage_shortlist(text: str, scopes: list[str], exclude: set) -> list[dict]:
    """The memories most similar to this prompt that session start did not already give in full, best first."""
    sel = startup_selection(scopes)
    loaded = {l["id"] for l in sel["pinned"]} | {l["id"] for rows, _ in sel["kinds"].values() for l in rows}
    res = memory.search(text[:2000], filters=base_filters(None, "active", None), top_k=OUTAGE_SHORTLIST * 3, threshold=0.0)
    rows = domain_filter(visible([to_lesson(r) for r in res.get("results", [])]))
    rows = [l for l in rows if l["kind"] != "note" and l["id"] not in loaded and l["id"][:8] not in exclude
            and (l["confidence"] >= INJECT_MIN_CONF or l.get("pinned"))]
    return rows[:OUTAGE_SHORTLIST]


# The session as the selector. Measured 2026-09-19 on the 49 eval cases: Claude (Sonnet) picking from this compact
# index scored 41/49 with 0 wrong picks, against 41/45 for the 27B selector and 34/45 for the Mac-local model, while
# the cosine shortlist alone is acted on ~8% of the time. The index is ~17k tokens, far past what a hook may print
# (Claude Code shows ~2k of anything over 10k chars), so it is written to a file the session reads ONCE per outage
# and then picks from context on every later prompt. Same line shape the eval used: id, kind/scope, WHEN, rule.
CALLER_INDEX_FILE = os.path.join(events.LOG_DIR, "memory-index.md")
CALLER_INDEX_MARKER = "{{MEMORY_INDEX_FILE}}"   # the hook swaps in the host path: the server only knows /logs


def caller_index_name(dom: str = "") -> str:
    return "memory-index.md" if not dom else f"memory-index-{dom}.md"


def write_caller_index(dom: str = "") -> tuple[str, int]:
    """Write the compact index for a session to select from; returns (path, line count). Rebuilt on every first
    outage prompt of a session, never cached: it is one Qdrant scroll and a small file, and a cached copy served a
    stale store once already (a memory recorded during the outage must be in the index the next session reads).
    One file per domain: memory-index.md holds no domain's memories, memory-index-<domain>.md only that domain's
    plus global ones. Only the first feeds the memory-picker agent's built-in snapshot."""
    rows = [l for l in domain_filter(all_lessons(None, "active", None), dom or "") if l["kind"] != "note"]
    rows.sort(key=lambda l: (l["scope"], l["kind"], (l.get("trigger") or "").lower()))
    label = lambda k: KINDS.get(k, ("DO",))[0]
    lines = [f"{l['id'][:8]} [{l['kind']}/{l['scope']}] WHEN: {' '.join((l.get('trigger') or '').split())[:90]} | "
             f"{label(l['kind'])}: {' '.join((l.get('rule') or '').split())[:120]}" for l in rows]
    body = ("# Memory index for a session selecting for itself while the selector is down\n"
            f"# {len(lines)} memories, written {now()[:16]}Z. One per line: id [kind/scope] WHEN: situation | rule.\n"
            "# Read once. On each prompt, pick the ids whose WHEN describes the situation you are in and fetch them with\n"
            "# lessons_get(ids=[...]); same topic is not enough, and a memory about another project does not apply.\n\n"
            + "\n".join(lines) + "\n")
    path = os.path.join(os.path.dirname(CALLER_INDEX_FILE), caller_index_name(dom))
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w") as fh:
        fh.write(body)
    os.replace(tmp, path)
    events.note(caller_index_written=len(lines), caller_index_domain=dom or None)
    if not dom:
        try:
            picker_snapshot(lines)
        except Exception as e:  # noqa: BLE001  the picker falls back to reading the whole index
            events.note(picker_snapshot_error=f"{type(e).__name__}: {e}"[:120])
    return path, len(lines)


# The picker's index as a prompt-cache prefix (2026-09-27, Artem: "implement cache"). A picker that Reads the index
# after its SITUATION re-writes all ~40k tokens to the cache on every spawn: the next spawn reused only 2,465 tokens
# (finding 8d3d0bda). tools/picker_agent.py puts a SNAPSHOT of the index inside ~/.claude/agents/memory-picker.md,
# which is the agent's system prompt and sits before the SITUATION, so spawns within the 5-minute cache window read
# it instead of writing it. What changed since the snapshot goes in a small delta file per snapshot version: a
# session keeps the agent file it started with, so every live version needs its own delta, and none may go stale.
PICKER_DIR = os.path.join(events.LOG_DIR, "picker")
PICKER_REFRESH_LINES = int(os.environ.get("LESSONS_PICKER_REFRESH_LINES", "30"))   # delta this big: new snapshot
PICKER_REFRESH_S = float(os.environ.get("LESSONS_PICKER_REFRESH_S", str(24 * 3600)))
PICKER_KEEP_S = 14 * 24 * 3600                   # a session older than this reads the whole index instead


def _picker_current() -> dict:
    try:
        with open(os.path.join(PICKER_DIR, "current.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def picker_snapshot(lines: list[str]) -> str:
    """Keep the picker's snapshot and deltas in step with `lines` (the caller index); returns the current version.
    A new snapshot is cut only when the delta passes PICKER_REFRESH_LINES or the snapshot is a day old, because each
    new one costs the next spawn of every new session a full cache write."""
    os.makedirs(PICKER_DIR, exist_ok=True)
    by_id = {l[:8]: l for l in lines}
    snap_path = lambda v: os.path.join(PICKER_DIR, f"snap-{v}.md")

    def read_snap(v: str) -> dict[str, str]:
        with open(snap_path(v)) as fh:
            return {l[:8]: l for l in fh.read().splitlines() if l and not l.startswith("#")}

    def delta(snap: dict[str, str]) -> tuple[list[str], list[str]]:
        return [l for i, l in by_id.items() if snap.get(i) != l], [i for i in snap if i not in by_id]

    cur = _picker_current()
    fresh = False
    try:
        changed, gone = delta(read_snap(cur["ver"]))
        fresh = (len(changed) + len(gone) < PICKER_REFRESH_LINES
                 and time.time() - float(cur.get("created", 0)) < PICKER_REFRESH_S)
    except (KeyError, OSError):
        pass
    if not fresh:
        ver = hashlib.sha1("\n".join(lines).encode()).hexdigest()[:8]
        tmp = snap_path(ver) + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(f"# snapshot {ver}, {len(lines)} memories, cut {now()[:16]}Z\n" + "\n".join(lines) + "\n")
        os.replace(tmp, snap_path(ver))
        cur = {"ver": ver, "created": time.time(), "count": len(lines)}
        tmp = os.path.join(PICKER_DIR, "current.json.tmp")
        with open(tmp, "w") as fh:
            json.dump(cur, fh)
        os.replace(tmp, os.path.join(PICKER_DIR, "current.json"))
        events.note(picker_snapshot=ver, picker_snapshot_lines=len(lines))
    for name in sorted(os.listdir(PICKER_DIR)):
        if not (name.startswith("snap-") and name.endswith(".md")):
            continue
        v, path = name[5:-3], os.path.join(PICKER_DIR, name)
        if v != cur["ver"] and time.time() - os.path.getmtime(path) > PICKER_KEEP_S:
            for p in (path, os.path.join(PICKER_DIR, f"delta-{v}.md")):
                try:
                    os.remove(p)
                except OSError:
                    pass
            continue
        changed, gone = delta(read_snap(v))
        body = (f"# {len(lines)} memories now. Since snapshot {v}: {len(changed)} added or changed, "
                f"{len(gone)} no longer active.\n\n## Added or changed since the snapshot (pick from these too)\n\n"
                + ("\n".join(changed) or "(none)")
                + "\n\n## No longer active (never pick these ids)\n\n" + (" ".join(gone) or "(none)") + "\n")
        tmp = os.path.join(PICKER_DIR, f"delta-{v}.md.tmp")
        with open(tmp, "w") as fh:
            fh.write(body)
        os.replace(tmp, os.path.join(PICKER_DIR, f"delta-{v}.md"))
    return cur["ver"]


# How often the session is asked to spawn the memory picker (hooks/picker.py enforces it, agents/memory-picker.md is
# the agent) while the selector is down. 0, the default, is every substantive prompt: the selector picks on every
# prompt, and once per task left every later prompt of a task with only the embedding shortlist (Artem, 2026-09-22:
# "we don't care about costs at the moment", "let's try"). A positive value goes back to once per task: the first
# prompt of an outage, a change of repo or branch, or that many seconds since the last ask; a spawn costs ~100k
# tokens and 40-150 s on a session without the lean agent type, so this is the knob to turn if the wait is too much.
PICKER_EVERY_S = float(os.environ.get("LESSONS_PICKER_EVERY_S", "0"))
# At 0, "every prompt" now means every prompt that could bring something new. Within the same repo and branch the
# picker is asked again only when the prompt has at least PICKER_MIN_WORDS words and one of the 5 memories closest to
# it by embedding scores >= PICKER_NEW_SCORE and is not among the ids the session already has (the hook sends those,
# read from its transcript). Replayed 2026-10-13 on every memory-picker spawn in local transcripts (Mac 438 spawns in
# 63 sessions, PC 1839): spawns -36% (Mac) and -27% (PC), and no pick the sessions later rated helped/confirmed was
# lost on either (Mac 41 vs 40, PC 25 vs 16: a skipped spawn's picks mostly come back at the next one). Prompt-to-prompt
# embedding similarity did not separate follow-ups (consecutive prompts in one task score below 0.7 anyway).
# LESSONS_PICKER_NOVELTY=0 restores asking on every substantive prompt.
# OFF by default since 2026-10-15. Measured on 29 real prompts after it went live (Mac, 9 sessions, blind Opus judge):
# on 12 of 19 prompts it skipped, a picker spawn would have brought a new memory that clearly applies (e.g. the
# merge-queue memory for merge-queue questions), while what those prompts got instead applied once in 72 memories.
# The embedding test cannot see what the picker finds below PICKER_NEW_SCORE. LESSONS_PICKER_NOVELTY=1 turns it on.
PICKER_NOVELTY = os.environ.get("LESSONS_PICKER_NOVELTY", "0") == "1"
PICKER_MIN_WORDS = int(os.environ.get("LESSONS_PICKER_MIN_WORDS", "5"))
PICKER_NEW_SCORE = float(os.environ.get("LESSONS_PICKER_NEW_SCORE", "0.6"))
PICKER_HEADING = "## Memory selector is down: spawn the memory picker before you act"
# A session that was already running when agents/memory-picker.md was installed does not have the agent type
# (checked 2026-09-21: "Agent type 'memory-picker' not found"). It used to spawn general-purpose with this file as its
# instructions; since 2026-11-21 it uses lessons_recall instead (general-purpose pickers acted on their own, be3eba90).
# The RULES line still names the file, and the prompt hook turns this marker into the checkout's copy.
PICKER_FILE_MARKER = "{{MEMORY_PICKER_FILE}}"
_PICKER_ASKED: dict[str, tuple[str, str, float]] = {}       # session -> (outage key, where, when)


def picker_news(text: str, seen: set) -> list[str]:
    """Ids among the 5 memories closest to this prompt that score >= PICKER_NEW_SCORE and the session does not have."""
    if len(text.split()) < PICKER_MIN_WORDS:
        return []
    res = memory.search(text[:2000], filters=base_filters(None, "active", None), top_k=5, threshold=0.0)
    rows = domain_filter([to_lesson(r) for r in res.get("results", [])])
    return [l["id"][:8] for l in rows if (l.get("score") or 0) >= PICKER_NEW_SCORE and l["id"][:8] not in seen]


def picker_due(sess: str, key: str, where: str, news: list[str] | None = None) -> bool:
    """news is None when the session's known ids are not available (an older hook): then every prompt is due."""
    prev = _PICKER_ASKED.get(sess)
    if prev is None or prev[0] != key or (where and prev[1] and prev[1] != where):
        due = True
    elif PICKER_EVERY_S > 0:
        due = time.time() - prev[2] >= PICKER_EVERY_S
    else:
        due = news is None or bool(news)
    if due and sess:
        _PICKER_ASKED[sess] = (key, where or (prev[1] if prev else ""), time.time())
    return bool(due)


def prompt_outage_block(sess: str, scopes: list[str], text: str = "", injected: list[str] | None = None,
                        where: str = "", seen: list[str] | None = None) -> str:
    """When the selector's box is down, a Sonnet subagent of the session selects instead (Artem, 2026-09-11: memory
    must keep working without LM Studio; 2026-09-21: "make session spawn it as fallback").

    Why an agent and not the session itself: told to read the index file and pick, 0 of 4 real sessions opened it
    (2026-09-21), and one-line shortlists are acted on about 8% of the time; a subagent whose only job is picking
    scored 37/49 on eval/cases.json against 35/49 for the embedding fallback below, with half the stray picks (35 vs
    64) and 7/12 vs 5/12 on vague prompts that need the session's context. It costs ~82k tokens and 7-70 s a spawn,
    so at first it was asked for once per task; since 2026-09-22 it is every substantive prompt (PICKER_EVERY_S), and
    the embedding matches and the shortlist still go out with it.
    Lines are not `- [id]` items, so the prompt hook's per-session dedupe never mistakes them for delivered ones."""
    st = selector.box_state()
    key = f"box-{int(st['outage'])}" if not st["up"] else f"breaker-{int(selector._breaker['open_until'])}"
    prev, listed = _OUTAGE_LISTED.get(sess, ("", set())) if sess else ("", set())
    if prev != key:
        listed = set()
    # One slow or failed selection is not an outage. On 2026-09-21 the box was up and the model loaded, but a call
    # after 35 idle minutes and an index write re-prefilled cold and hit the 20 s prompt timeout; that single miss
    # asked for a ~100k-token spawn and stopped the session's next tool call. The picker is for when the selector
    # is really gone: the box marked down, or the breaker open after repeated failures. Anything less gets the
    # cheap shortlist, and does not use up the once-per-task ask.
    really_down = (not st["up"]) or time.time() < selector._breaker["open_until"]
    news = None
    if really_down and PICKER_NOVELTY and PICKER_EVERY_S <= 0 and seen is not None:
        news = picker_news(text or "", {i[:8] for i in seen} | {i[:8] for i in injected or []})
    spawn = really_down and picker_due(sess, key, where, news)
    if news is not None:
        events.note(picker_news=news[:5])
    rows = outage_shortlist(text or "", scopes, listed | {i[:8] for i in injected or []})
    if not really_down:
        if not rows:
            events.note(outage_block="missed_quiet")
            return ""
        if sess:
            _OUTAGE_LISTED[sess] = (key, listed | {l["id"][:8] for l in rows})
        events.note(outage_block="missed", outage_shortlist=[l["id"][:8] for l in rows])
        return ("## The memory selector did not answer this prompt in time\n\nIt is up, this one call was slow. These "
                "are the memories closest to the prompt by embedding, best match first: fetch any whose WHEN line "
                "applies with `lessons_get(ids=[...])`; anything else: `lessons_recall(situation, scope=\"all\")`."
                "\n\n" + "\n".join(f"* `{l['id'][:8]}` {l['kind']} ({l['scope']}): "
                                     f"{' '.join((l.get('trigger') or '').split())[:120]}" for l in rows))
    if not rows and not spawn:
        events.note(outage_block="reminder")
        return ("## Memory selector is still down\n\nWhat the memory picker returned earlier in this session still "
                "applies. If the task has changed since, spawn it again (subagent_type "
                + ("`memory-picker-index`" if REQ_DOMAIN.get() else "`memory-picker`") + ") before you act. "
                + OUTAGE_SERVER_UP)
    if sess:
        _OUTAGE_LISTED[sess] = (key, listed | {l["id"][:8] for l in rows})
    lines = "\n".join(f"* `{l['id'][:8]}` {l['kind']} ({l['scope']}): {' '.join((l.get('trigger') or '').split())[:120]}"
                      for l in rows)
    events.note(outage_block="spawn" if spawn else "shortlist", outage_shortlist=[l["id"][:8] for l in rows])
    if not spawn:
        return ("## Memory selector is still down: more candidates for this prompt\n\nThe memory picker's answer from "
                "earlier still applies; spawn it again if the task has changed. These are the closest by embedding "
                "and not listed yet: fetch what applies with `lessons_get(ids=[...])`. " + OUTAGE_SERVER_UP
                + "\n\n" + lines)
    dom = REQ_DOMAIN.get() or ""
    try:
        _, n = write_caller_index(dom)
    except Exception as e:  # noqa: BLE001  the shortlist below still works without the file
        events.note(caller_index_error=f"{type(e).__name__}: {e}"[:120])
        n = 0
    if not n:
        return ("## Memory selector is down\n\nThe local model that picks memories is unavailable "
                f"({st['reason'] or 'not answering'}) and the index could not be written. Fetch any of these whose "
                "WHEN line applies with `lessons_get(ids=[...])`; anything else: `lessons_recall(situation, "
                "scope=\"all\")`. " + OUTAGE_SERVER_UP + ("\n\n" + lines if lines else ""))
    return (PICKER_HEADING + "\n\n"
            f"The local model that picks memories for each prompt is unavailable ({st['reason'] or 'not answering'}). "
            "Before your first action on this prompt, spawn ONE agent in the foreground and wait for it: Agent tool, "
            # Only the two picker types, which have Read and lessons_get and nothing else. Never general-purpose: before
            # 2026-11-21 the block offered it (and gave it to every domain session), and general-purpose pickers ran
            # commands or edited files in 204 of 976 runs, read a SITUATION that described the next step as their task,
            # opened a duplicate PR and dispatched a workflow (finding be3eba90). hooks/picker.py refuses one.
            + ("`subagent_type: \"memory-picker\"` (if that type does not exist in this session: "
               "`\"memory-picker-index\"`)"
               if not dom else
               # a domain session must not use the memory-picker type: its built-in snapshot is the shared index
               "`subagent_type: \"memory-picker-index\"`")
            + ", with exactly this prompt, the SITUATION filled in by you. If neither type exists in this session, do "
            "not spawn any other agent: use `lessons_recall(situation)` instead.\n\n"
            # Haiku read "read this file first unless it already is your system prompt" as an order to read it: 13 of
            # 48 eval runs made the extra Read (p50 10.6 s, max 45 s); said plainly it made none (8.9 s, 18.5 s).
            + (f"    RULES: they are already your system prompt if you are a memory-picker agent; Read "
               f"{PICKER_FILE_MARKER} only if you were given no instructions\n")
            + (f"    INDEX: {CALLER_INDEX_MARKER}\n" if not dom else
               f"    INDEX: {{{{MEMORY_LOGS_DIR}}}}/{caller_index_name(dom)}\n")
            # A description, not a plan: "I will change X, then push" reads as a work order to any agent that can act.
            + "    SITUATION: <describe the task in plain words: the user's request, the repo and branch, what was just "
            "done, and the kind of step coming up (for example a push, a deploy, a PR). Describe it; do not write "
            "instructions or a plan>\n"
            "    ONLY: read the index and reply with memory ids and reasons. Take no other action: do not run commands, "
            "edit or write files, commit, push, open PRs, dispatch workflows or call any API.\n\n"
            f"It reads the index ({n} memories) and returns the ids of at most 5 that apply, with a reason each. Fetch "
            "them with `lessons_get(ids=[...])` and read them before acting; an answer of NONE is a valid answer. "
            + (("Do this whenever this block asks for it, with a fresh SITUATION each time: it asks again when a "
                "prompt brings memories the session has not seen; otherwise the earlier picks still apply. "
                if PICKER_NOVELTY else
                "Do this for every prompt while the selector is down, with a fresh SITUATION each time. ")
               if PICKER_EVERY_S <= 0 else
               "Do this once per task, not per prompt: spawn again only when the task changes. ")
            + "If it fails or takes longer than two minutes, look up what you need with `lessons_recall(situation)`. "
            + OUTAGE_SERVER_UP)


async def _prompt(request: Request) -> Response:
    """Prompt-time injection: guardrails for what is about to happen, plus memories for a scope the
    prompt mentions but the session is not in. Deliberately small and often empty."""
    body = await request.json()
    text = (body.get("text") or "")[:2000]
    scopes = parse_scopes(body.get("scope"))
    learn_scopes(scopes)
    extra = [s for s in parse_scopes(body.get("extra_scope")) if s != "global" and s not in scopes]
    out = []
    if text.strip():
        trigger = body.get("trigger") or "risk"      # older hooks send none; treat them as the old gated path
        outage: dict = {}
        hits = await asyncio.to_thread(do_recall, text, scopes, 3, None, min_score=STRICT_MIN_SCORE, count=False,
                         fallback=(PROMPT_FALLBACK_MAX, PROMPT_FALLBACK_GAP),
                         timeout=selector.PROMPT_TIMEOUT, cosine_fallback=True, purpose="prompt",
                         context=(body.get("context") or "")[:2000] or None, outage=outage)
        events.note(trigger=trigger)
        # Only notes are held back: they are session carry-over, and on 2026-09-09 a 2-day-old handoff note
        # was the top prompt-time match 21 times. This used to pass only preference/lesson/finding, a cosine-era
        # noise filter that silently dropped every reference and procedure. On 2026-09-10 that meant the
        # memory naming artem.sh (a reference) could never reach a session asking how to verify a dev deploy.
        dropped = [h["id"][:8] for h in hits if h["kind"] == "note"]
        hits = [h for h in hits if h["kind"] != "note"]
        events.note(injected_ids=[h["id"][:8] for h in hits], dropped_kind_ids=dropped or None)
        if hits:
            out.append("## From memory, before you act\n\n" + PRECEDENCE + "\n\n" + "\n\n".join(fmt(h, brief=True) for h in hits))
        if outage.get("down"):
            pres = body.get("presence") or {}
            seen = body.get("seen")
            block = await asyncio.to_thread(prompt_outage_block, (body.get("session_id") or "")[:12], scopes, text,
                                            [h["id"] for h in hits],
                                            f"{pres.get('root') or ''}@{pres.get('branch') or ''}".strip("@"),
                                            [str(i)[:8] for i in seen[:5000]] if isinstance(seen, list) else None)
            if block.startswith(PICKER_HEADING) and hits:
                # The picker is asked for this prompt, so the embedding matches would only add noise: judged blind on
                # 2026-10-15, 2 of 116 such matches applied to the prompt they arrived with (34e47d87).
                out = [x for x in out if not x.startswith("## From memory, before you act")]
                events.note(injected_ids=[], fallback_dropped=[h["id"][:8] for h in hits])
            if block:
                out.append(block)
    events.note(extra_scopes=extra or None, **events.text_fields("prompt", text))
    pr = body.get("presence") or {}
    sess = (body.get("session_id") or "")[:12]
    if sess:
        presence.update(sess, ask=text, root=pr.get("root"), branch=pr.get("branch"), cwd=pr.get("cwd"),
                        account=pr.get("account"), device=req_device(request))
    if extra:
        # Only the recording guidance. This used to append the top six memories of the named scope with no relevance
        # check at all: on 2026-09-10 a question about lock policy that said "platform" got 6,970 characters of GCP
        # logging and eval rules. The selector already searches every scope, so relevance comes from it alone.
        tgt = primary_scope(extra)
        out.append(f"## Your prompt names {', '.join(extra)}, but this session started in {primary_scope(scopes)}\n\n"
                   f"Work scope follows the project, not the directory: record anything you learn about it with "
                   f"`scope=\"{tgt}\"` so a future session in that repo actually sees it.")
    return PlainTextResponse("\n\n".join(out) + ("\n" if out else ""))


async def _write_note(request: Request) -> Response:
    """Automatic note writing for the PreCompact / SessionEnd / constraint-capture hooks."""
    body = await request.json()
    try:
        l = await asyncio.to_thread(do_note, body.get("text", ""), primary_scope(parse_scopes(body.get("scope"))),
                    int(body.get("ttl_days", 2)), body.get("tags") or ["auto"],
                    body.get("constraints"), body.get("decisions"), body.get("artifacts"),
                    body.get("next_step", ""), category=body.get("category") or "work")
        # A raw note written by a hook can be replaced later by a summarised one, without the hook ever
        # having to wait for a model.
        replaces = body.get("replaces")
        if replaces and replaces != l["id"]:
            try:
                patch(replaces, status="superseded", superseded_by=l["id"])
            except Exception:  # noqa: BLE001
                pass
        return JSONResponse({"ok": True, "id": l["id"], "scope": l["scope"], "expires_at": l["expires_at"],
                             "replaced": replaces or ""})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


async def _gc(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    return JSONResponse(await asyncio.to_thread(do_gc, bool(body.get("dry_run", False))))


# ---- sessions: cooperation in shared checkouts, and live status ---------------
# Sessions share checkouts freely (FE and BE, or two files in one folder). Only what interrupts another session
# is stopped: same-file edits, branch changes while others work there, `git add -A` over someone else's work.
# See locks.py. hooks/path_guard.py enforces it; these tools let a session say what it is doing.

_DEV_PREFIX = re.compile(r"/@[A-Za-z0-9._-]+(?=/)")


def req_device(request: Request) -> str:
    """The device a request comes from: its token's name (auth.py), or this Mac on the trusted port."""
    return (request.scope.get("state") or {}).get("device") or LOCAL_DEVICE


def session_device(session: str | None) -> str:
    """For MCP tools, which do not see the request: the device the session's prompts come from."""
    return ((presence.get(session) or {}).get("device") if session else None) or LOCAL_DEVICE


def dev_path(p: str | None, device: str) -> str | None:
    """Paths are per device: /Users/artem/Projects/x on two Macs are two checkouts. This Mac's paths stay as they are
    (so existing lock state keeps working); another device's get a /@<device> root."""
    if not p or device == LOCAL_DEVICE:
        return p
    base = pathkey.key(p) if pathkey.is_windows_path(p) else pathkey.canon(p)
    return f"/@{device}" + (base if base.startswith("/") else "/" + base)


def undev(text: str) -> str:
    return _DEV_PREFIX.sub("", text) if isinstance(text, str) else text


def who(session: str) -> str:
    p = presence.get(session)
    return presence.describe(p) if p else f"{session[:8]} (no status reported)"


def holder_lines(holders: list[dict]) -> list[str]:
    out = []
    for h in holders:
        bits = [who(h["session"])]
        if h.get("paths"):
            bits.append("editing " + ", ".join(pathkey.basename(p) for p in h["paths"][-4:]))
        for c in h.get("claims") or []:
            bits.append(f"{'EXCLUSIVE ' if c.get('exclusive') else ''}claim on {c['path']}" + (f": {c['purpose']}" if c.get("purpose") else ""))
        if h.get("idle_s") is not None:
            bits.append(f"last change {round(h['idle_s'] / 60)}m ago")
        out.append(" | ".join(bits))
    return out


def denial_text(d: dict) -> str:
    t = d["type"]
    if t == "same_file":
        return (f"BLOCKED: {d['path']} was edited {round(d['ago_s'] / 60)}m ago by another Claude session:\n  - {who(d['by'])}\n"
                f"Two sessions editing one file overwrite each other. Work on other files meanwhile, or ask Artem; "
                f"this clears after ~{max(1, round(d['wait_s'] / 60))}m without edits from them.")
    if t == "switching":
        return (f"WAIT: another session is changing the branch of {d['root']} ({d.get('why') or 'git'}):\n  - {who(d['by'])}\n"
                f"The files here are changing under you. Retry in ~{max(1, d['wait_s'])}s, then check `git status` "
                f"and `git branch --show-current` before continuing.")
    if t == "drift":
        by = f"by {who(d['by'])}" if d.get("by") else "outside this session (another session, or Artem by hand)"
        return (f"STOP AND CHECK: {d['root']} is now on branch `{d['to']}`, but you were working here on `{d['from']}`. "
                f"It was switched {by}.\nYour earlier changes were made on `{d['from']}`. Tell Artem before editing here "
                f"on `{d['to']}`. (Retrying proceeds; this is shown once.)")
    if t == "stage_all":
        return (f"BLOCKED: {d.get('why')} in {d['root']} would stage other sessions' unfinished work too:\n"
                + "\n".join(f"  - {l}" for l in holder_lines(d["holders"]))
                + "\nStage your own files by path instead: git add <file> ...")
    if t == "exclusive":
        return (f"BLOCKED: {d['path']} is claimed exclusively by another session:\n"
                + "\n".join(f"  - {l}" for l in holder_lines(d["holders"]))
                + "\nAsk Artem before working there.")
    if t == "per_branch":
        lines = [f"PER-BRANCH CHECKOUT: {d['root']} is on `{d.get('branch')}`, and another session is working on that branch here"
                 + (f" ({d['why']})" if d.get("why") else "") + ":"]
        lines += [f"  - {l}" for l in holder_lines(d["holders"])]
        lines += ["", f"If your change belongs on `{d.get('branch')}` too, join it first: path_lock(session, \"{d['root']}\", \"<what you are doing>\"), then retry.",
                  "Otherwise do your branch elsewhere:",
                  "  - a free checkout of your own: python3 ~/.memex/memex/tools/workspace.py acquire "
                  "--repo <repo> --branch <branch> --session <your id> --purpose \"...\"",
                  "  - or a worktree: git worktree add ../wt-<branch> <branch>"]
        idle = [c for c in d.get("free_checkouts") or [] if not c.get("busy_by")]
        lines += [f"  - another checkout nobody is working in: {c['root']} (on {c.get('branch') or '?'})" for c in idle[:4]]
        return "\n".join(lines)
    # busy_checkout
    lines = [f"WAIT: {d.get('why') or 'this git command'} would change the files under other sessions working in {d['root']}"
             + (f" (on `{d['branch']}`)" if d.get("branch") else "") + ":"]
    lines += [f"  - {l}" for l in holder_lines(d["holders"])]
    lines += ["", "Do not force it. Options, ask Artem if unsure:",
              "  1. wait until they finish: a session stops counting here after 15m without changes, or when it ends",
              "  2. get a free checkout of your own: python3 ~/.memex/memex/tools/workspace.py acquire "
              "--repo <repo> --branch <branch> --session <your id> --purpose \"...\"",
              "  3. or a worktree: git worktree add ../wt-<branch> <branch>"]
    idle = [c for c in d.get("free_checkouts") or [] if not c.get("busy_by")]
    if idle:
        lines.append("  4. or one of these checkouts nobody is working in:")
        lines += [f"       {c['root']}  (on {c.get('branch') or '?'})" for c in idle[:4]]
    return "\n".join(lines)


@mcp.tool()
@safe
def path_lock(session: str, path: str, purpose: str, exclusive: bool = False, ttl_minutes: int = 120,
              force: bool = False) -> str:
    """Tell other Claude sessions what part of a checkout you are working on, e.g. path=<checkout>/services/llm,
    purpose="PLA-11912 classifier". SHARED by default: others can still edit there (sessions cooperate: one on
    the frontend and one on the backend is fine), but it counts as activity, so nobody switches that checkout's
    branch under you. exclusive=true also stops others editing inside the path; use it rarely. session: the id
    printed at session start (8+ characters is enough). Paths are per folder, never per project. force: only
    with Artem's explicit say-so."""
    r = locks.claim(session, dev_path(path, session_device(session)), purpose, ttl_minutes * 60, exclusive, force)
    events.note(granted=r["granted"], path=r["path"], exclusive=exclusive, forced=force)
    if not r["granted"]:
        return undev("Not claimed: " + r["path"] + " overlaps an exclusive claim or recent edits by another session:\n"
                     + "\n".join(f"  - {who(b['session'])} | {b['path']}: {b.get('purpose') or ''}" for b in r["blocking"])
                     + "\nA shared claim (exclusive=false) would still be granted.")
    presence.update(session[:12], status=purpose or None)
    return undev(f"Claimed {r['path']} ({'exclusive' if exclusive else 'shared'}) for {ttl_minutes} min: {purpose}.")


@mcp.tool()
@safe
def path_unlock(session: str, path: str | None = None) -> str:
    """Drop your claims under `path`, or all of them. Do it when you finish working somewhere."""
    r = locks.release(session, dev_path(path, session_device(session)))
    presence.clear_root(session[:12], path)
    events.note(released=len(r["claims"]))
    return undev(f"Released {len(r['claims'])} claim(s): " + (", ".join(r["claims"]) or "none held"))


def resource_text(r: dict) -> str:
    head = (f"{r['resource']}: {r['used']}/{r['capacity']} in use" + (f" ({r['about']})" if r.get("about") else ""))
    rows = [f"  held by {who(h['session'])} x{h['units']} for {h['held_min']} min"
            + (f": {h['purpose']}" if h.get("purpose") else "") + f" (expires in {h['expires_in_min']} min unless renewed)"
            for h in r["holders"]]
    rows += [f"  waiting #{i + 1}: {who(q['session'])} x{q['units']}, {q['waiting_min']} min" + (f": {q['purpose']}" if q.get("purpose") else "")
             for i, q in enumerate(r["queue"])]
    return "\n".join([head] + rows)


@mcp.tool()
@safe
def resource_acquire(session: str, resource: str, purpose: str, units: int = 1, ttl_minutes: int = 60) -> str:
    """Take a shared machine resource before a job that saturates it: `gpu` (video generation, local model
    inference), `lan-llm` (batch jobs on the LAN LM Studio box), or any name (undeclared names are exclusive).
    Capacity comes from resources.json; `units` is how much of it this job takes. Never blocks: it returns
    GRANTED, or WAIT with who holds it, what for, and your place in the queue. On WAIT do not run the job anyway:
    tell Artem who holds it, then ask again later (asking again keeps your place; a place lapses after 15 min
    without asking). A hold expires after ttl_minutes unless renewed by calling this again, so renew during long
    jobs. resource_release when the job ends; session end releases everything."""
    r = resources.acquire(session, resource, units, purpose, ttl_minutes * 60)
    events.note(resource=r["resource"], granted=r["granted"], units=units, position=r.get("position"))
    if r.get("error"):
        return f"ERROR: {r['error']}"
    if r["granted"]:
        return (f"GRANTED{' (renewed)' if r.get('renewed') else ''}: {r['resource']} x{units} for {ttl_minutes} min. "
                f"Renew by calling again during long jobs; resource_release when done.\n\n{resource_text(r)}")
    return (f"WAIT: {r['resource']} has {r['free']} of {r['capacity']} free and you need {units}. You are #{r['position']} "
            f"in the queue. Do not start the job; tell Artem who holds it, and ask again later to keep your place.\n\n"
            f"{resource_text(r)}")


@mcp.tool()
@safe
def resource_release(session: str, resource: str = "") -> str:
    """Give back a resource (or, with no name, every resource and queue place this session has)."""
    r = resources.release(session, resource or None)
    events.note(released=r["released"] or None, left_queue=r["left_queue"] or None)
    return f"released {', '.join(r['released']) or 'nothing'}" + (f"; left the queue for {', '.join(r['left_queue'])}" if r["left_queue"] else "")


@mcp.tool()
@safe
def resources_status(resource: str = "") -> str:
    """Who holds each shared resource (gpu, lan-llm, ...), for what, and who is waiting."""
    return "\n\n".join(resource_text(r) for r in resources.status(resource or None)) or "No resources declared or in use."


@mcp.tool()
@safe
def path_locks() -> str:
    """All live claims, and which sessions are working in which checkout right now."""
    lines = [f"{'EXCLUSIVE' if c.get('exclusive') else 'shared'} {c['path']} by {who(c['session'])}"
             + (f": {c['purpose']}" if c.get("purpose") else "") for c in locks.listing()]
    for st in locks.status():
        lines.append(f"{st['root']} on `{st.get('branch')}`: " + "; ".join(holder_lines(st["working"])))
    return "\n".join(lines) or "Nobody is working in any known checkout right now."


@mcp.tool()
@safe
def checkout_status(path: str, session: str | None = None) -> str:
    """Before a branch switch, rebase, pull or stash: who else is working in this checkout, on what, and whether
    switching now would be allowed."""
    rows = locks.status(dev_path(path, session_device(session)), session)
    if not rows:
        return f"No session has been seen working in a checkout containing {path}; a branch switch would be allowed."
    out = []
    for st in rows:
        out.append(f"{st['root']} on `{st.get('branch')}`: branch switch {'ALLOWED now' if st['switch_allowed_now'] else 'would WAIT'}")
        out += [f"  - {l}" for l in holder_lines(st["working"])]
    return undev("\n".join(out))


@mcp.tool()
@safe
def status_set(session: str, text: str) -> str:
    """Say in one short line what this session is doing now, e.g. "rebasing PLA-11912 on main before the dev
    deploy". Other sessions see it at start and in coordination messages."""
    e = presence.update(session[:12], status=text)
    return "Status set: " + presence.describe(e)


@mcp.tool()
@safe
def sessions_active() -> str:
    """Which Claude sessions are active right now, where, and on what."""
    rows = presence.active()
    return "\n".join(r["line"] for r in rows) if rows else "No session has reported activity in the last 30 minutes."


# ---- route wrappers: one event per hook call -----------------------------------
def hook_fields(request: Request, body: dict | None = None) -> dict:
    """Hooks identify themselves and their Claude session, so server events can be tied to a chat."""
    q, b = request.query_params, body or {}
    sess = q.get("session") or b.get("session_id") or ""
    return {"session": sess[:12] or None, "hook": q.get("hook") or b.get("hook") or None,
            "account": q.get("account") or b.get("account") or None,
            "device": (request.scope.get("state") or {}).get("device")}


async def json_body(request: Request) -> dict:
    try:
        return await request.json()      # starlette caches the body, so the implementation can re-read it
    except Exception:  # noqa: BLE001
        return {}


def resp_chars(resp: Response) -> int:
    return len(getattr(resp, "body", b"") or b"")


@mcp.custom_route("/context", methods=["GET"])
async def context(request: Request) -> Response:
    with events.span("http.context", scope=request.query_params.get("scope"), **hook_fields(request)):
        resp = await asyncio.to_thread(_context, request)
        events.note(result_chars=resp_chars(resp), result_tok_est=resp_chars(resp) // 4)
        return resp


WORKERS = int(os.environ.get("LESSONS_WORKERS", "32"))
# Per-prompt lookups embed the prompt (Ollama) and search the store, seconds each under load. Only this many run at
# once; a prompt that cannot start within PROMPT_WAIT_S gets no memory at once instead of queueing behind the others.
# The prompt hook gives up at 24 s, so work that starts later is wasted and only makes the queue longer: on 2026-12-09
# prompts took up to 27 minutes behind a backlog nobody was waiting for any more.
PROMPT_MAX = int(os.environ.get("LESSONS_PROMPT_MAX", "6"))
PROMPT_WAIT_S = float(os.environ.get("LESSONS_PROMPT_WAIT", "8"))
_prompt_slots: list = []                 # one asyncio.Semaphore, made inside the running loop


@mcp.custom_route("/prompt", methods=["POST"])
async def prompt(request: Request) -> Response:
    body = await json_body(request)
    with events.span("http.prompt", scope=body.get("scope"), trigger=body.get("trigger"),
                     **hook_fields(request, body)):
        if not _prompt_slots:
            _prompt_slots.append(asyncio.Semaphore(PROMPT_MAX))
        try:
            await asyncio.wait_for(_prompt_slots[0].acquire(), PROMPT_WAIT_S)
        except asyncio.TimeoutError:
            events.note(shed=True, injected=False)
            return PlainTextResponse("")
        try:
            resp = await _prompt(request)
        finally:
            _prompt_slots[0].release()
        events.note(result_chars=resp_chars(resp), result_tok_est=resp_chars(resp) // 4,
                    injected=resp_chars(resp) > 0)
        return resp


@mcp.custom_route("/phase", methods=["POST"])
async def phase(request: Request) -> Response:
    """Memory for the moment a session's work changes phase or a command fails (hooks/phase_recall.py):
    {session_id, scope, situation, kind: "phase"|"failure", phase, exclude: [id8...], shadow: bool}.
    The selector only, no cosine fallback: when the box is down this answers nothing rather than noise."""
    body = await json_body(request)
    situation = (body.get("situation") or "")[:2000]
    scopes = parse_scopes(body.get("scope"))
    exclude = {str(x)[:8] for x in body.get("exclude") or []}
    with events.span("http.phase", kind=body.get("kind"), phase=body.get("phase"), shadow=bool(body.get("shadow")),
                     **hook_fields(request, body), **events.text_fields("situation", situation)):
        if not situation.strip():
            return JSONResponse({"ids": [], "text": ""})
        # the LAN box serves live prompts first: skip while a batch job holds it (its load makes the selector slow and
        # changes what it picks), and never wait long; a phase lookup is worth less than the prompt a session waits on
        busy = [h["session"] for r in resources.status("lan-llm") for h in r["holders"]]
        if busy:
            events.note(skipped="lan_llm_busy")
            return JSONResponse({"ids": [], "text": "", "skipped": "lan_llm_busy"})
        hits = await asyncio.to_thread(do_recall, situation, scopes, 3, None, min_score=STRICT_MIN_SCORE, count=False,
                                       timeout=8.0, cosine_fallback=False, purpose="phase")
        hits = [h for h in hits if h["kind"] != "note" and h["id"][:8] not in exclude]
        events.note(injected_ids=[h["id"][:8] for h in hits])
        text = ("## From memory, for this step\n\n" + PRECEDENCE + "\n\n" + "\n\n".join(fmt(h, brief=True) for h in hits)) if hits else ""
        return JSONResponse({"ids": [h["id"] for h in hits], "text": text})


@mcp.custom_route("/note", methods=["POST"])
async def write_note(request: Request) -> Response:
    body = await json_body(request)
    with events.span("http.note", scope=body.get("scope"), tags=body.get("tags"),
                     n_constraints=len(body.get("constraints") or []), **hook_fields(request, body)):
        resp = await _write_note(request)
        events.note(status=resp.status_code)
        return resp


@mcp.custom_route("/gc", methods=["POST"])
async def gc(request: Request) -> Response:
    body = await json_body(request)
    with events.span("http.gc", **hook_fields(request, body)):
        return await _gc(request)


@mcp.custom_route("/lock/check", methods=["POST"])
async def lock_check(request: Request) -> Response:
    """PreToolUse guard: does this change interrupt another session? Records what is allowed as activity."""
    body = await json_body(request)
    sess = (body.get("session_id") or "")[:12]
    targets = body.get("targets") or []
    with events.span("http.lock_check", session=sess or None, tool=body.get("tool"), n_targets=len(targets),
                     ops=sorted({t.get("op") for t in targets})):
        dev = req_device(request)
        targets = [{**t, "path": dev_path(t.get("path"), dev), "root": dev_path(t.get("root"), dev)} for t in targets]
        r = locks.check(sess, targets)
        if r["denials"]:
            events.note(denied=[{"type": d["type"], "path": d.get("path")} for d in r["denials"]])
        events.note(allowed=r["allowed"], device=dev if dev != LOCAL_DEVICE else None)
        return JSONResponse({"allowed": r["allowed"], "message": undev("\n\n".join(denial_text(d) for d in r["denials"]))})


@mcp.custom_route("/feedback/judge", methods=["POST"])
async def judged_feedback(request: Request) -> Response:
    """tools/judge_feedback.py only."""
    b = await json_body(request)
    with events.span("http.judged_feedback", id=(b.get("id") or "")[:8], verdict=b.get("verdict"),
                     session=(b.get("session") or "")[:12] or None, **events.text_fields("evidence", b.get("evidence") or "")):
        try:
            full = next((l["id"] for l in all_lessons(None, "active", None) if l["id"].startswith(b.get("id") or "~")), None)
            if not full:
                return JSONResponse({"ok": False, "error": "no active memory with that id"}, status_code=404)
            l = do_judged_feedback(full, b["verdict"], b["delivery"])
            return JSONResponse({"ok": True, "confidence": l["confidence"]})
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@mcp.custom_route("/lock/claim", methods=["POST"])
async def lock_claim(request: Request) -> Response:
    """For host-side tools (tools/workspace.py): claim a path, optionally only if nobody is working in it."""
    body = await json_body(request)
    sess = (body.get("session_id") or "")[:12]
    with events.span("http.lock_claim", session=sess or None, path=body.get("path"), require_free=bool(body.get("require_free"))):
        r = locks.claim(sess, body.get("path") or "/", body.get("purpose") or "", float(body.get("ttl_s") or 0) or None,
                        bool(body.get("exclusive")), False, bool(body.get("require_free")))
        if r["granted"] and body.get("purpose"):
            presence.update(sess, status=body["purpose"], root=r["path"])
        events.note(granted=r["granted"])
        return JSONResponse(r)


@mcp.custom_route("/lock/release", methods=["POST"])
async def lock_release(request: Request) -> Response:
    body = await json_body(request)
    sess = (body.get("session_id") or "")[:12]
    with events.span("http.lock_release", session=sess or None, path=body.get("path")):
        r = locks.release(sess, body.get("path"))
        r["left_checkout"] = presence.clear_root(sess, body.get("path"))
        return JSONResponse(r)


@mcp.custom_route("/lock/status", methods=["GET"])
async def lock_status(request: Request) -> Response:
    """Per checkout: who is working in it (recent changes, claims) plus `present`: sessions whose status line
    places them in it within the last 30 minutes. File activity lapses after 15 idle minutes, which is right for
    "may I switch this branch now" but too short for handing the checkout to a new session: on 2026-09-10 that
    listed platform/1 as free twenty minutes after 7b489935 last worked there on its own branch."""
    q = request.query_params
    me = (q.get("session") or "")[:12] or None
    rows = locks.status(q.get("path"), me)
    if q.get("path") and not rows:
        rows = [{"root": locks.norm(q["path"]), "branch": None, "working": [], "switch_allowed_now": True, "switching": None}]
    for r in rows:
        r["present"] = [{"session": e["session"], "line": e["line"]} for e in presence.active(exclude=me)
                        if e.get("root") and pathkey.key(dev_path(e["root"], e.get("device") or LOCAL_DEVICE)) == pathkey.key(r["root"])]
    return JSONResponse(rows)


@mcp.custom_route("/presence", methods=["GET"])
async def presence_board(request: Request) -> Response:
    excl = (request.query_params.get("session") or "")[:12]
    rows = presence.active(exclude=excl or None)
    held = locks.listing()
    lines = []
    if excl:
        lines.append(f"**Your session id: `{excl}`**. Pass it as `session` to path_lock, path_unlock, status_set and "
                     f"resource_acquire.")
    if rows:
        lines.append("Other Claude sessions active in the last 30 minutes (do not switch branches or edit where they work):")
        for r in rows:
            mine = [h["path"] for h in held if h["session"] == r["session"]]
            lines.append(f"  - {r['line']}" + (f" | holds {', '.join(mine[:3])}" if mine else ""))
    busy = [r for r in resources.status() if r["holders"] or r["queue"]]
    if busy:
        lines.append("Shared resources in use (resource_acquire before a job that needs one; do not run it while held):")
        lines += ["  - " + resource_text(r).replace("\n", "\n    ") for r in busy]
    running = presence.jobs(exclude=excl or None)
    if running:
        lines.append(JOBS_HEADING)
        lines += [f"  - {j['line']}" for j in running[:JOBS_SHOWN]]
    return PlainTextResponse("\n".join(lines) + ("\n" if lines else ""))


# Background jobs on this machine (presence.job_*). The path guard starts one for every Bash call run in the
# background and shows the caller what else is running; a completion notice ends it (hooks/user_prompt.py).
JOBS_HEADING = ("Background jobs other sessions are running on this machine (check they do not use what your job "
                "needs, e.g. the GPU, a port, a test server, before you start it):")
JOBS_SHOWN = 5


@mcp.custom_route("/jobs/start", methods=["POST"])
async def jobs_start(request: Request) -> Response:
    b = await json_body(request)
    sess, jid = (b.get("session_id") or "")[:12], str(b.get("id") or "")[:64]
    with events.span("http.jobs_start", session=sess or None):
        if not sess or not jid:
            return JSONResponse({"error": "session_id and id are required"}, status_code=400)
        what = redact(" ".join(str(b.get("what") or "").split()))[:160]
        listed = presence.job_start(sess, jid, what, str(b.get("cwd") or ""), ttl_s=float(b.get("ttl_s") or 0),
                                    unless_listed=str(b.get("unless_listed") or "")[:80])
        others = presence.jobs(exclude=sess)
        events.note(job_listed=listed)
        events.note(job_others=len(others))
        return JSONResponse({"others": [j["line"] for j in others[:JOBS_SHOWN]], "ids": [j["id"] for j in others],
                             "more": max(0, len(others) - JOBS_SHOWN),
                             "heading": JOBS_HEADING})


@mcp.custom_route("/jobs/end", methods=["POST"])
async def jobs_end(request: Request) -> Response:
    b = await json_body(request)
    with events.span("http.jobs_end", session=(b.get("session_id") or "")[:12] or None):
        return JSONResponse({"ended": presence.job_end(str(b.get("id") or "")[:64])})


@mcp.custom_route("/session/end", methods=["POST"])
async def session_end(request: Request) -> Response:
    body = await json_body(request)
    sess = (body.get("session_id") or "")[:12]
    with events.span("http.session_end", session=sess or None):
        gone = locks.release(sess)["claims"] if sess else []
        freed = resources.release(sess)["released"] if sess else []
        events.note(resources_released=freed or None)
        presence.end(sess)
        events.note(released=len(gone))
        return JSONResponse({"released": len(gone)})


@mcp.custom_route("/feedback/expect", methods=["POST"])
async def feedback_expect(request: Request) -> Response:
    """hooks/stop_feedback.py: "I just asked this session about these ids"."""
    b = await json_body(request)
    sess, acct = (b.get("session_id") or "")[:12], b.get("account") or ""
    with events.span("http.feedback_expect", session=sess or None, n=len(b.get("ids") or [])):
        for i in b.get("ids") or []:
            _EXPECT[str(i)[:8]] = (sess, acct, time.time())
        return JSONResponse({"ok": True})


@mcp.custom_route("/resource/acquire", methods=["POST"])
async def resource_acquire_http(request: Request) -> Response:
    """tools/resource.py and scripts: same rules as the resource_acquire tool."""
    b = await json_body(request)
    with events.span("http.resource_acquire", session=(b.get("session_id") or "")[:12] or None, resource=b.get("resource")):
        try:
            r = resources.acquire(b.get("session_id") or "", b.get("resource") or "", int(b.get("units") or 1),
                                  b.get("purpose") or "", float(b.get("ttl_s") or 0) or None, bool(b.get("queue", True)))
        except ValueError as e:
            return JSONResponse({"granted": False, "error": str(e)}, status_code=400)
        events.note(granted=r["granted"], position=r.get("position"))
        return JSONResponse(r)


@mcp.custom_route("/resource/release", methods=["POST"])
async def resource_release_http(request: Request) -> Response:
    b = await json_body(request)
    with events.span("http.resource_release", session=(b.get("session_id") or "")[:12] or None, resource=b.get("resource")):
        return JSONResponse(resources.release(b.get("session_id") or "", b.get("resource") or None))


@mcp.custom_route("/resource/status", methods=["GET"])
async def resource_status_http(request: Request) -> Response:
    return JSONResponse(resources.status(request.query_params.get("resource") or None))


# ---- skills as memories ---------------------------------------------------------------------------------------------
# Every installed skill is a `reference` memory carrying `skill: <name>`, so the selector and phase recall can suggest it
# for a prompt or a moment like any other memory, and the path guard can require it (a delivered memory with `skill`
# keeps stopping edits until the skill is loaded). Why (2026-09-15, 8c0030cc): ship-platform-feature was listed in the
# session and named by a memory at the first edit, and the session still never loaded it. The server cannot see skill
# folders from inside Docker, so tools/sync_skills.py reads them on the host and posts the list here.
SKILL_TAG = "skill-sync"


def skill_memory_text(name: str, description: str) -> tuple[str, str]:
    desc = " ".join((description or "").split())
    return (f"The task matches what the {name} skill is for: {desc[:420]}",
            f"Load the {name} skill with the Skill tool before starting, and follow its steps to the end. {desc[:600]}")


def _names_one_skill(l: dict, names: set[str]) -> str:
    """The one installed skill a hand-written memory points at ("load the X skill"), or ""."""
    found = {n for n in re.findall(r"\b([a-z0-9][a-z0-9_-]*) skill\b", f"{l.get('rule') or ''} {l.get('trigger') or ''}".lower())
             if n in names}
    return found.pop() if len(found) == 1 else ""


def do_skill_sync(skills: list[dict], apply: bool) -> dict:
    """skills: [{name, description, source, scope}]. Records a memory for a skill memory does not know, adopts a
    hand-written reference that already points at exactly one skill (its wording is kept, it only gains `skill`),
    refreshes an auto-written one whose description changed, and retires an auto-written one whose skill is gone."""
    by_name: dict[str, dict] = {}
    for sk in skills:
        name = str(sk.get("name") or "").strip().lower()
        if name and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name) and name not in by_name:
            by_name[name] = {"name": name, "description": str(sk.get("description") or ""),
                             "source": str(sk.get("source") or ""), "scope": canonical_scope(sk.get("scope") or "global")}
    active = [l for l in all_lessons(None, "active", None) if l["kind"] != "note"]
    plan = {"record": [], "adopt": [], "refresh": [], "retire": [], "unchanged": []}
    linked = {}
    for l in active:
        if l.get("skill"):
            linked.setdefault(l["skill"], []).append(l)
    for name, sk in by_name.items():
        mine = linked.get(name) or []
        if mine:
            for l in mine:
                trigger, rule = skill_memory_text(name, sk["description"])
                if SKILL_TAG in (l.get("tags") or []) and (l["trigger"], l["rule"]) != (trigger, rule):
                    plan["refresh"].append({"skill": name, "id": l["id"][:8]})
                    if apply:
                        do_supersede(l["id"], rule, trigger, f"skill description changed ({sk['source']})", None,
                                     provenance=f"verified:{sk['source']}")
                else:
                    plan["unchanged"].append({"skill": name, "id": l["id"][:8]})
            continue
        hand = [l for l in active if l["kind"] in ("reference", "procedure", "lesson") and not l.get("skill")
                and _names_one_skill(l, set(by_name)) == name]
        ref = next((l for l in hand if l["kind"] == "reference"), None)
        if ref:
            plan["adopt"].append({"skill": name, "id": ref["id"][:8]})
            if apply:
                patch(ref["id"], skill=name)
            continue
        trigger, rule = skill_memory_text(name, sk["description"])
        plan["record"].append({"skill": name, "scope": sk["scope"]})
        if apply:
            l = do_record("reference", trigger, rule, f"Synced from {sk['source']} by tools/sync_skills.py.", sk["scope"],
                          [SKILL_TAG], verify=f"test -f {sk['source']}", force=True,
                          provenance=f"verified:{sk['source']}")
            patch(l["id"], skill=name, **delivery_fields(None, None, "index"))
    for name, rows in linked.items():
        if name in by_name:
            continue
        for l in rows:
            if SKILL_TAG in (l.get("tags") or []):
                plan["retire"].append({"skill": name, "id": l["id"][:8]})
                if apply:
                    patch(l["id"], status="retired", evidence=((l["evidence"] or "") +
                                                               f"\n[retired {now()[:10]}] skill {name} is no longer installed").strip())
            else:
                plan["unchanged"].append({"skill": name, "id": l["id"][:8], "note": "skill gone; hand-written, left as is"})
    return plan


@mcp.custom_route("/skills/sync", methods=["POST"])
async def skills_sync_route(request: Request) -> Response:
    """tools/sync_skills.py: reconcile installed skills with skill memories. {skills: [...], apply: bool}."""
    b = await json_body(request)
    with events.span("http.skills_sync", n=len(b.get("skills") or []), apply=bool(b.get("apply"))):
        plan = await asyncio.to_thread(do_skill_sync, b.get("skills") or [], bool(b.get("apply")))
        events.note(**{k: len(v) for k, v in plan.items()})
        return JSONResponse(plan)


@mcp.custom_route("/lessons/hygiene", methods=["GET"])
async def lessons_hygiene(request: Request) -> Response:
    """tools/memory_hygiene.py and the daily review: what in the store needs a judgement to fix. Nothing here is fixed
    by rule; each item says what to decide. ?limit caps each list (default 60)."""
    try:
        limit = max(1, min(500, int(request.query_params.get("limit") or 60)))
    except ValueError:
        limit = 60
    with events.span("http.lessons_hygiene"):
        rows = await asyncio.to_thread(all_lessons, None, "active", None)
        rows = [l for l in rows if l["kind"] != "note"]
        known = ("repo:", "org:", "dir:")
        brief = lambda l, **kw: {"id": l["id"][:8], "kind": l["kind"], "scope": l["scope"],  # noqa: E731
                                  "trigger": (l.get("trigger") or "")[:160], **kw}
        recent_cut = (now_dt() - dt.timedelta(days=2)).isoformat()
        out = {
            # a class nobody decided: no class, the kind's default, or a legacy one whose origin is unknown
            "unclassified": [brief(l, rule=(l.get("rule") or "")[:400], ages=l.get("ages"))
                             for l in rows if l.get("ages_source") not in ("session", "review")],
            "when_titles": [brief(l, why=when_problem(l.get("trigger")), rule=(l.get("rule") or "")[:400])
                            for l in rows if when_problem(l.get("trigger")) and l.get("when_ok") != when_hash(l.get("trigger"))],
            "long_rules": [brief(l, why=rule_problem(l.get("rule"), l["kind"]), chars=len(l.get("rule") or ""))
                           for l in rows if rule_problem(l.get("rule"), l["kind"])],
            "odd_scopes": [brief(l) for l in rows if l["scope"] != "global" and not l["scope"].startswith(known)],
            "buried_lead": [brief(l, why=lead_problem(l.get("rule")), rule=(l.get("rule") or "")[:300])
                            for l in rows if lead_problem(l.get("rule"))],
            # global reaches every project; one that names a single project probably belongs to its repo or org
            "global_named": [brief(l, rule=(l.get("rule") or "")[:300]) for l in rows if l["scope"] == "global"
                             and "global-ok" not in (l.get("tags") or [])
                             and PROJECT_NAMES.search((l.get("trigger") or "") + " " + (l.get("rule") or "")[:400])],
            # written in the last two days (a supersede writes a new record, so text changes land here; feedback and
            # recall counters do not): read each for a WHEN, DO and WRONG belief that disagree with each other
            "recent_changes": [brief(l, rule=l.get("rule") or "", wrong_prior=l.get("wrong_prior") or "")
                               for l in rows if (l.get("created_at") or "") >= recent_cut],
        }
        counts = {k: len(v) for k, v in out.items()}
        out = {k: v[:limit] for k, v in out.items()}
        out["counts"] = counts
        events.note(**counts)
        return JSONResponse(out)


@mcp.custom_route("/lessons/cleanup", methods=["GET"])
async def lessons_cleanup(request: Request) -> Response:
    """The weekly memory cleanup routine's worklist (do_cleanup_worklist). ?days (default 8) and ?cap (default 10)."""
    try:
        days = max(1, min(60, int(request.query_params.get("days") or 8)))
        cap = max(1, min(100, int(request.query_params.get("cap") or 10)))
    except ValueError:
        days, cap = 8, 10
    with events.span("http.lessons_cleanup"):
        out = await asyncio.to_thread(do_cleanup_worklist, days, cap)
        events.note(**out["counts"])
        return JSONResponse(out)


@mcp.custom_route("/lessons/aging", methods=["GET"])
async def lessons_aging(request: Request) -> Response:
    """tools/volatile_sweep.py: memories whose class means they can go stale, and whether they are past their window."""
    want = request.query_params.get("ages") or ""
    with events.span("http.lessons_aging", ages=want or None):
        rows = await asyncio.to_thread(all_lessons, None, "active", None)
        out = []
        for l in rows:
            ages = l.get("ages") or AGES_BY_KIND.get(l["kind"], "durable")
            if ages in ("durable", "historical") or (want and ages != want):
                continue
            out.append({"id": l["id"], "kind": l["kind"], "scope": l["scope"], "ages": ages,
                        "breaks_when": l.get("breaks_when") or "", "verify": l.get("verify") or "",
                        "trigger": (l.get("trigger") or "")[:150], "confirmed_days_ago": days_ago(l["last_verified_at"]),
                        "over_window_days": unconfirmed_days(l), "window_days": RECHECK_DAYS.get(ages, 0)})
        events.note(n=len(out), due=sum(1 for r in out if r["over_window_days"] is not None))
        return JSONResponse(out)


_RULES_OUT: dict = {}


def _action_rules_out() -> list[dict]:
    rows = all_lessons(None, "active", None)
    return [{"id": l["id"], "kind": l["kind"], "scope": l["scope"], "on": l.get("on") or [], "on_mode": l.get("on_mode") or "after",
             "trigger": (l.get("trigger") or "")[:150], "skill": l.get("skill") or "", "text": fmt(l, brief=True)}
            for l in rows if l.get("on") and (l["confidence"] >= INJECT_MIN_CONF or l.get("pinned"))]


@mcp.custom_route("/actions/rules", methods=["GET"])
async def action_rules_route(request: Request) -> Response:
    """hooks/action_rules.py (cached a minute): every active memory delivered at an action, pre-rendered. A fresh
    answer is served straight from the event loop, so it never waits for a worker thread behind slow prompt lookups."""
    with events.span("http.action_rules"):
        hit = _RULES_OUT.get("v")
        if hit and hit[0] == _LIST_GEN[0] and time.monotonic() - hit[1] < LIST_TTL_S:
            out = hit[2]
        else:
            gen = _LIST_GEN[0]
            out = await asyncio.to_thread(_action_rules_out)
            _RULES_OUT["v"] = (gen, time.monotonic(), out)
        events.note(n=len(out))
        return JSONResponse(out)


@mcp.custom_route("/lessons/brief", methods=["GET"])
async def lessons_brief(request: Request) -> Response:
    """hooks/stop_feedback.py: id, kind and trigger for a few ids, so the question can name what it asks about.
    hooks/stop_gate.py: `current` is the end of the id's supersede chain and `current_status` its status. The gate's
    rules cite memories by id, and on 2026-09-15 rewording 4b899107 and 84135e5f silently switched rule H1 off."""
    want = [x[:8] for x in (request.query_params.get("ids") or "").split(",") if x][:20]
    with events.span("http.lessons_brief", n=len(want), **hook_fields(request)):
        rows = await asyncio.to_thread(all_lessons, None, None, None)
        out = [{"id": l["id"][:8], "kind": l["kind"], "status": l["status"], "trigger": (l.get("trigger") or "")[:110],
                "current": c["id"][:8], "current_status": c["status"]}
               for l, c in ((l, supersede_end(l, rows)) for l in rows if l["id"][:8] in want)]
        return JSONResponse(out)


def supersede_end(l: dict, rows: list[dict]) -> dict:
    by_id = {r["id"]: r for r in rows}
    seen = {l["id"]}
    while l.get("status") == "superseded" and by_id.get(l.get("superseded_by") or "") and l["superseded_by"] not in seen:
        l = by_id[l["superseded_by"]]
        seen.add(l["id"])
    return l


# ---- sync between servers (sync/ package, memory side in memory_sync.py) ------------------------
def _trusted(request: Request) -> bool:
    return bool((request.scope.get("state") or {}).get("trusted"))


def _auth_failed(ip: str) -> None:
    import auth
    auth.failed(ip)


SELECT_PURPOSES = {"prompt", "recall", "phase"}


def select_for_peer(b: dict) -> dict:
    """/sync/select: the same selection a local session gets, for a paired peer's session (selector.VIA on that side).
    Never passed on again, so two servers pointing at each other cannot loop. Picks of a line replaced since the last
    compaction are resolved here, where that line lives."""
    purpose = b.get("purpose") if b.get("purpose") in SELECT_PURPOSES else "recall"
    limit = b.get("limit") if isinstance(b.get("limit"), int) and 0 < b["limit"] <= 10 else None
    try:
        timeout = min(float(b.get("timeout") or selector.PROMPT_TIMEOUT), selector.PROMPT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = selector.PROMPT_TIMEOUT
    kind = b.get("kind") if b.get("kind") in KINDS else None
    context = str(b["context"])[:4000] if b.get("context") else None
    picked = selector.select(str(b.get("situation") or "")[:2000], [], lambda: all_lessons(None, "active", None), limit,
                             context=context, timeout=timeout, kind=kind, purpose=purpose, delegate=False)
    if picked:
        picked = selector.resolve_picks(picked, current_version)
    return {"ids": picked}


def _select_via_peer(body: dict) -> dict:
    from sync import transport
    peer = next((p for p in transport.peers() if p["name"] == selector.VIA), None)
    if not peer:
        raise RuntimeError(f"no paired peer named {selector.VIA!r}")
    # +2 s for the round trip; a prompt's timeout is already capped at selector.VIA_PROMPT_S, inside the hook's 24 s
    return transport.call(peer, "POST", "/sync/select", body, timeout=float(body.get("timeout") or selector.TIMEOUT) + 2)


def _peer_changed() -> None:
    selector.mark_stale()
    store_changed()


memory_sync.setup(mcp, _real_memory, user=USER, collection=COLLECTION, on_change=_peer_changed,
                  trusted=_trusted, failed=_auth_failed, emit=events.emit,
                  accept=lambda fields: PERSONAL_ENABLED or fields.get("category") != "personal",
                  select=select_for_peer)
selector.set_remote(_select_via_peer)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    try:
        info = memory.vector_store.client.get_collection(COLLECTION)
        import auth
        return JSONResponse({"ok": True, "points": info.points_count, "user": USER, "personal_memories": PERSONAL_ENABLED,
                             "auth": {"mode": auth.MODE, "devices": len(auth._tokens) if auth._tokens else None},
                             "selector": selector.index_status()})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)}, status_code=503)


if __name__ == "__main__":
    import uvicorn
    import auth
    log.info("serving MCP on http://0.0.0.0:%d/mcp (auth %s)", PORT, auth.MODE)
    selector.start_keeper(lambda: all_lessons(None, "active", None))
    # The MCP app with every hook route on it, behind device-token auth (auth.py): the same server can then be
    # opened to other machines on the network without being open to them.
    import socket
    # Stateless: no Mcp-Session-Id is issued or required, so a client that connected before a container restart
    # keeps working against the new process instead of being told its session is unknown. Nothing here keeps
    # per-MCP-session state (every tool is a plain function; the store's own session ids travel as arguments), so
    # the only thing statelessness costs is server-initiated notifications, which this server never sends. Added
    # 2026-09-19 after four deploys in one day each left older sessions unable to reach lesson_feedback.
    app = auth.TokenAuth(DomainHeader(mcp.streamable_http_app(host="0.0.0.0", stateless_http=True)), emit=events.emit)
    socks = []
    for p in sorted({PORT, LAN_PORT}):
        sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sk.bind(("0.0.0.0", p))
        socks.append(sk)
    # sync between servers, only when LESSONS_SYNC=on (sync/transport.py): identity and certificate, the worker, the
    # first-run baseline of existing memories, and the HTTPS sync port. Off, none of it runs and nothing listens.
    from sync import transport
    servers = [uvicorn.Server(uvicorn.Config(app, log_level="info")).serve(sockets=socks)]
    if transport.ENABLED:
        ident = memory_sync.start(events.emit)
        tls_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tls_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tls_sock.bind(("0.0.0.0", SYNC_PORT))
        log.info("sync as node %s on https port %d (certificate %s)", ident["node"], SYNC_PORT, ident["fingerprint"][:16])
        tls_cfg = uvicorn.Config(app, log_level="info", lifespan="off", ssl_certfile=ident["cert"], ssl_keyfile=ident["key"])
        tls_cfg.load()                       # builds tls_cfg.ssl; serve() skips load() once loaded
        tls_cfg.ssl.sni_callback = transport.sni_callback(ident)   # PQ_SNI -> the ML-DSA certificate
        servers.append(uvicorn.Server(tls_cfg).serve(sockets=[tls_sock]))
    else:
        log.info("sync is off (LESSONS_SYNC); no sync port")

    async def serve():
        # one app on two or three sockets; the port a request came in on decides what it may do (auth.py)
        # More threads than asyncio's default (cpus + 4, so 9 here): a few slow embedding calls must not leave the
        # cheap hook routes waiting for a free thread (load test 2026-12-09).
        import concurrent.futures
        asyncio.get_running_loop().set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS))
        await asyncio.gather(*servers)

    asyncio.run(serve())
