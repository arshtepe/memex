"""Pick the memories that bear on a task, using a model instead of cosine distance.

Cosine measures whether two texts embed near each other, which is a proxy for "about the same thing"
and says nothing about "would change what I do". Measured on this store: real matches score 0.62-0.80
and unrelated text scores 0.55-0.60, so no threshold separates them. On 2026-09-09 that put a Gmail
push-notification lesson in front of a CI monitor event fifteen times, and answering one CI question
returned 1,449 tokens where 147 were useful.

The whole index sits in the system prompt so the serving model prefix-caches it: the first call after a
rebuild pays ~10s, every call after that lands in ~0.5s because only the task line is new. That is why
the index is rebuilt on a timer and not on every write.

Benchmarked by eval/run_eval.py, 2026-09-09, qwen3.8-27b: 33/35 cases, 93% recall, zero false positives.

Everything here fails soft. Any error, timeout, missing key or unreachable host returns None and the
caller falls back to cosine.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.request

try:
    import events
except Exception:  # noqa: BLE001  (lets eval/run_eval.py import this module outside the container)
    events = None

def lm_studio_url(default: str = "http://127.0.0.1:1234/v1") -> str:
    """The LM Studio address: $LM_STUDIO_URL, else the repo's .env (the one place it is set), else a local default."""
    if os.environ.get("LM_STUDIO_URL"):
        return os.environ["LM_STUDIO_URL"]
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")) as fh:
            for line in fh:
                if line.strip().startswith("LM_STUDIO_URL="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return default


ENABLED = os.environ.get("LESSONS_SELECTOR", "1") not in ("0", "false", "")
# Which API a model is reached through.
#   openai     any server with the OpenAI-compatible Chat Completions API (POST <url>/chat/completions): LM Studio,
#              Ollama, vLLM, OpenAI, OpenRouter, CoreWeave. The default, and what the local box runs.
#   anthropic  Anthropic's native Messages API through the official SDK. Not its OpenAI-compatibility endpoint: that
#              one gives no control over prompt caching, and the whole index is one cached prefix.
PROVIDERS = ("openai", "anthropic")
ANTHROPIC_URL = "https://api.anthropic.com"
DEFAULT_KEY_FILE = os.environ.get("LESSONS_SELECTOR_KEY_FILE", "/run/secrets/llm_key")
KEY_DIR = os.environ.get("LESSONS_SELECTOR_KEY_DIR", "/run/secrets/lessons")      # where a relative key_file lives
MODELS_FILE = os.environ.get("LESSONS_SELECTOR_MODELS_FILE", "/app/config/selector/models.json")
# Extra fields merged into a Chat Completions body. Default: the ones the local Qwen setup was tuned with (thinking
# off, greedy). Hosted APIs reject fields they don't know, so give those {} or what that API takes, e.g.
# {"max_completion_tokens": 48} for OpenAI reasoning models (it replaces max_tokens).
LOCAL_EXTRA_BODY = {"temperature": 0.0, "reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}}
# While a model below the first is serving, how often to check whether a better one is back. Rare on purpose: each
# check probes the models above, and a switch warms the new model with the whole index first.
PROMOTE_EVERY = float(os.environ.get("LESSONS_SELECTOR_PROMOTE_EVERY", "900"))


def _parse_extra_body(raw: str | None) -> tuple[dict, str]:
    if raw is None or not raw.strip():
        return dict(LOCAL_EXTRA_BODY), ""
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("not a JSON object")
        return value, ""
    except ValueError as e:
        return {}, f"LESSONS_SELECTOR_EXTRA_BODY ignored: {e}"


def model_entry(d: dict, i: int = 0) -> dict:
    """One model of the list, filled in and checked. Raises ValueError on a bad entry."""
    if not isinstance(d, dict):
        raise ValueError(f"model {i}: not an object")
    provider = str(d.get("provider") or "openai").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"model {i}: provider must be one of {', '.join(PROVIDERS)}, not {provider!r}")
    if not d.get("model"):
        raise ValueError(f"model {i}: no model id")
    url = os.path.expandvars(str(d.get("url") or ""))
    if provider == "openai" and not url.startswith(("http://", "https://")):
        raise ValueError(f"model {i}: an openai model needs its base URL, e.g. http://127.0.0.1:1234/v1")
    extra = d.get("extra_body")
    if extra is None:
        extra = dict(LOCAL_EXTRA_BODY) if provider == "openai" else {}
    elif not isinstance(extra, dict):
        raise ValueError(f"model {i}: extra_body must be an object")
    key_file = str(d.get("key_file") or DEFAULT_KEY_FILE)
    if not os.path.isabs(key_file):
        key_file = os.path.join(KEY_DIR, key_file)
    effort = str(d.get("effort") or "").strip().lower()
    if effort and (provider != "anthropic" or effort not in ("low", "medium", "high")):
        raise ValueError(f"model {i}: effort is for anthropic models: low, medium or high")
    domains = d.get("domains") or []
    if not isinstance(domains, list) or not all(isinstance(x, str) and x.strip() for x in domains):
        raise ValueError(f"model {i}: domains must be a list of domain names, e.g. [\"globex\"]")
    return {"name": str(d.get("name") or f"{provider}:{d['model']}"), "provider": provider, "model": str(d["model"]),
            "url": (url or ANTHROPIC_URL).rstrip("/"), "key_file": key_file, "extra_body": extra,
            "domains": [x.strip() for x in domains], "effort": effort}


def load_models(_single_only: bool = False) -> tuple[list[dict], str]:
    """The ordered model list: $LESSONS_SELECTOR_MODELS (JSON), else the models file, else the single model set by the
    older per-setting variables. A bad list is reported and replaced by that single model, never half-used."""
    raw, source = (None, "") if _single_only else (os.environ.get("LESSONS_SELECTOR_MODELS"), "LESSONS_SELECTOR_MODELS")
    if not _single_only and not (raw and raw.strip()):
        try:
            with open(MODELS_FILE) as fh:
                raw, source = fh.read(), MODELS_FILE
        except OSError:
            raw = None
    error = ""
    if raw and raw.strip():
        try:
            parsed = json.loads(raw)
            items = parsed.get("models") if isinstance(parsed, dict) else parsed
            if not isinstance(items, list) or not items:
                raise ValueError("no models listed")
            return [model_entry(x, i) for i, x in enumerate(items)], ""
        except ValueError as e:
            error = f"{source} ignored: {e}"
    extra, extra_error = _parse_extra_body(os.environ.get("LESSONS_SELECTOR_EXTRA_BODY"))
    provider = (os.environ.get("LESSONS_SELECTOR_PROVIDER") or "openai").strip().lower()
    single = {"provider": provider if provider in PROVIDERS else "openai",
              "model": os.environ.get("LESSONS_SELECTOR_MODEL", "qwen/qwen3.8-27b"),
              "url": os.environ.get("LESSONS_SELECTOR_ANTHROPIC_URL", "") if provider == "anthropic"
              else (os.environ.get("LESSONS_SELECTOR_URL") or lm_studio_url()),
              "extra_body": extra, "key_file": DEFAULT_KEY_FILE}
    return [model_entry(single)], "; ".join(x for x in (error, extra_error) if x)


def split_models(models: list[dict]) -> tuple[list[dict], dict]:
    """(the shared failover chain, {domain: its own models in order}). A model with `domains` serves only requests from
    sessions in those domains (scopes.json), and only when the shared chain cannot answer, so a paid key set for work
    (e.g. an Anthropic key on the work account) is never spent on other projects. It is never part of the shared chain:
    failover cannot move every session onto it. If every model listed is domain-only, the shared chain is the single
    model set by the older per-setting variables."""
    shared = [m for m in models if not m.get("domains")]
    by_domain: dict = {}
    for m in models:
        for dom in m.get("domains") or []:
            by_domain.setdefault(dom, []).append(m)
    if not shared:
        shared = [m for m in load_models(_single_only=True)[0]]
    return shared, by_domain


_ALL_MODELS, CONFIG_ERROR = load_models()
MODELS, DOMAIN_MODELS = split_models(_ALL_MODELS)
_active = {"i": 0, "since": time.time(), "promote_checked": 0.0}
_switch_lock = threading.Lock()


def current() -> dict:
    """The model serving right now: the first of the list that was available at the last check."""
    return MODELS[min(_active["i"], len(MODELS) - 1)]


TIMEOUT = float(os.environ.get("LESSONS_SELECTOR_TIMEOUT", "15"))          # model-initiated recall
PROMPT_TIMEOUT = float(os.environ.get("LESSONS_SELECTOR_PROMPT_TIMEOUT", "20"))  # every-prompt path.
# Was 3s. On 2026-09-10 every real prompt through the new pipeline timed out at 3s against a cold prefix
# (11-20s measured), so memory never arrived. The user's call: memory arriving matters more than prompt latency.
# The hook allows 24s and Claude Code allows the hook 30s, so this must stay under both.
BREAKER_FAILS = int(os.environ.get("LESSONS_SELECTOR_BREAKER_FAILS", "2"))
BREAKER_OPEN_S = float(os.environ.get("LESSONS_SELECTOR_BREAKER_OPEN_S", "300"))
WARM_EVERY = float(os.environ.get("LESSONS_SELECTOR_WARM_EVERY", "240"))
# The warm-up must be allowed to outlast a COLD prefill of the whole index, or it can never make the box fast.
# Measured 2026-09-19 against the live box with a 27.7k-token index: cold 81.6s, then 3.4s on the very next
# call sharing that prefix (24x). Every timeout in this file was below 81.6s - prompt 20s, recall 15s, warm 60s
# - so after a model load or a cache eviction each attempt aborted the prefill that would have made the next
# one fast, and the selector could not recover on its own: it served the cosine fallback for 21 hours on
# 2026-09-18/19 and did not come back when the model was finally loaded. This timeout is the only one that may
# exceed a live request's patience, because nothing waits on it.
WARM_TIMEOUT = float(os.environ.get("LESSONS_SELECTOR_WARM_TIMEOUT", "180"))
MIN_CONF = float(os.environ.get("LESSONS_SELECTOR_MIN_CONF", "0.30"))
# Is the box there at all? Probed in the background, so a prompt never waits on a box that is known to be down: on
# 2026-09-11 a prompt sat through the whole 20s timeout against an unreachable box and then got nothing.
PROBE_EVERY_UP = float(os.environ.get("LESSONS_SELECTOR_PROBE_UP", "60"))
PROBE_EVERY_DOWN = float(os.environ.get("LESSONS_SELECTOR_PROBE_DOWN", "15"))
CONNECT_TIMEOUT = float(os.environ.get("LESSONS_SELECTOR_CONNECT_TIMEOUT", "1.5"))
# A box that answers but has unloaded its model never comes back on its own: the probe only LISTS models, so it
# sees "no model loaded" forever while LM Studio waits for a request to JIT-load one. Measured 2026-09-17: the box
# went up at 14:46:37 and down again at 14:47:37 (one probe interval), and the selector then made zero calls all
# day while 97 prompts fell back to the shortlist. So when that is the only thing wrong, ask for the load: one
# tiny completion, from the background probe only, at most every WAKE_EVERY seconds.
WAKE_EVERY = float(os.environ.get("LESSONS_SELECTOR_WAKE_EVERY", "600"))
WAKE_TIMEOUT = float(os.environ.get("LESSONS_SELECTOR_WAKE_TIMEOUT", "180"))   # a cold load can take minutes
# Off unless turned on. The model box can be a shared desktop GPU that also runs other GPU work, where loading a
# local model while that GPU is busy is unwelcome. This server cannot tell from here: the `gpu` resource covers
# this machine, and the model box's own load is not ours to inspect. So the fix ships opt-in, with
# LESSONS_SELECTOR_WAKE=1 in .env; with it off the box keeps waiting for a human, as it did before.
WAKE_ENABLED = os.environ.get("LESSONS_SELECTOR_WAKE", "").strip().lower() not in ("", "0", "false", "no")
_box = {"up": True, "reason": "", "since": time.time(), "outage": 0.0, "checked": 0.0, "woke": 0.0}
REBUILD_DELAY = float(os.environ.get("LESSONS_SELECTOR_REBUILD_DELAY", "3"))   # batch a burst of writes
INDEX_TTL = float(os.environ.get("LESSONS_SELECTOR_INDEX_TTL", "900"))   # 15 min
TRIGGER_CHARS = int(os.environ.get("LESSONS_SELECTOR_TRIGGER_CHARS", "150"))
RULE_CHARS = int(os.environ.get("LESSONS_SELECTOR_RULE_CHARS", "300"))
MAX_PICKS = int(os.environ.get("LESSONS_SELECTOR_MAX", "3"))

# Wording matters more than the model here: a precision-first phrasing of this same prompt scored 74%
# against this one's 94%, and produced MORE false positives, not fewer. An earlier scope paragraph that
# said "prefer memories in that scope" turned the SCOPE line into a filter: a mobile-app iOS task asked
# from a monorepo terminal returned NONE instead of the build-number lesson. Do not "tighten" any of this
# without re-running eval/run_eval.py, which imports this exact string. A later "repo-scoped memories need
# evidence of that repo" rule did it a third time (4 cases went NONE, 2026-09-10): give the model no scope rule.
PROMPT = """You are given an index of memories written by past engineering sessions. Select the ones worth showing to an engineer who is about to start the task below.

Include a memory when it names the same system, error, tool, command or failure the task involves, or when it would save the engineer a step, a wrong turn, or a repeated mistake. When a memory plainly covers the task, select it: missing one is worse than including one extra.

Exclude a memory that merely shares a word or a general topic with the task. "Notification" in a CI event is not the same thing as a Gmail push notification. A browser cache is not a Redis cache.

Each memory shows the scope it was filed under. Judge by the task text, not by the scope: a task can name a project the session was not opened in. Use scope only to break a tie between two memories that fit the task equally well.

The TASK is what you select for. It may come with CONTEXT describing the session: the project it is working in and the last few things said. Use CONTEXT to work out what a short or vague TASK refers to ("push it": push what, in which project). Select a memory because of what the TASK needs, never because the CONTEXT happens to mention its topic; a thank-you or a plain yes needs nothing.

Pick at most {max_picks}, best first. Answer NONE only when nothing in the index relates to the work at hand.
Answer with ids only, comma separated, nothing else. No brackets, no prose.

MEMORIES:
{index}"""

_lock = threading.Lock()
_cache: dict = {"text": None, "built": 0.0, "n": 0}
_last_error: str = ""
# Circuit breaker. With a 20s budget, a LAN box that is off or asleep would stall EVERY prompt for 20s. After
# BREAKER_FAILS consecutive failures, user-facing calls skip the selector for BREAKER_OPEN_S; the background
# keeper keeps probing and closes it the moment the model answers again.
_breaker = {"fails": 0, "open_until": 0.0}
BACKGROUND = {"phase"}     # lookups no session waits on: their failures must not touch the box state or the breaker

# Two synced servers, one model box (docs/two-servers.md). Each server kept its own index, with lines in the order
# memories reached it, so LM Studio's cache held only one of the two at a time: on 2026-09-16, a minute after the Mac
# and the PC paired, every switch between them re-prefilled ~25k tokens (~38 s, past the 20 s timeout) and both
# selectors went down. With VIA naming a paired peer, this server asks that peer to select: one index and one cached
# prefix, and the same code, prompt and model as before, so what gets picked does not change. It warms nothing on the
# box itself while the peer answers, and calls the box directly only when the peer cannot be reached.
VIA = os.environ.get("LESSONS_SELECTOR_VIA", "").strip()
VIA_RETRY_S = float(os.environ.get("LESSONS_SELECTOR_VIA_RETRY", "60"))   # after a failed peer, go direct this long
# ... doubling with each failure in a row, up to VIA_RETRY_MAX_S. A flat 60 s cost nearly every prompt the whole peer
# timeout while the peer was away: 2026-12-18, prompts came more than 60 s apart, so 10 of 10 waited 14 s on a peer
# that was unreachable.
VIA_RETRY_MAX_S = float(os.environ.get("LESSONS_SELECTOR_VIA_RETRY_MAX", "900"))
_remote = None                  # set_remote(fn): fn(body) -> {"ids": [...] or None}; raises when the peer is unreachable
_via = {"ok": 0, "failed": 0, "last_error": "", "down_until": 0.0, "undecided_until": 0.0, "streak": 0, "inflight": 0}
_via_lock = threading.Lock()
# When the peer answers "could not decide" its box is down, and that box is ours too: ask again only after this long.
# Every prompt still paid a round trip, and a peer that stalled held the prompt hook past its own limit (2026-12-09:
# 258 prompts in 14 days got no memory because the server waited 25 s while the hook gives up at 24 s).
VIA_UNDECIDED_S = float(os.environ.get("LESSONS_SELECTOR_VIA_UNDECIDED", "30"))
# The most a prompt waits for the peer: well inside the prompt hook's 24 s, with room for the cosine fallback after it.
VIA_PROMPT_S = float(os.environ.get("LESSONS_SELECTOR_VIA_PROMPT", "12"))


# One loaded context is shared by all of LM Studio's parallel slots, and every selection carries the whole index. On
# 2026-09-16 the model was loaded with 60,160 tokens and the index was ~25k: once one server selected for two machines,
# a prompt, a background phase lookup and a write warm-up overlapped (~75k) and LM Studio answered "Context size has
# been exceeded" to all three, opening the breaker. So a call is admitted only while what is in flight plus itself fits
# the loaded context (read from LM Studio's model list on every probe; LESSONS_SELECTOR_CONTEXT overrides). Prompts
# and recalls wait a little for room; warm-ups and phase lookups, which nobody waits on, step aside instead.
# Fitting the context is not enough: only one slot holds the warm index, so a second call at the same time re-prefills
# ~25k tokens in another slot and both miss the 20 s timeout (measured the same afternoon: 4 overlapping selections,
# the 2 admitted together both timed out). One call at a time costs a warm call's ~1 s per queued call instead.
CONCURRENCY = int(os.environ.get("LESSONS_SELECTOR_CONCURRENCY", "1"))
CTX_OVERRIDE = int(os.environ.get("LESSONS_SELECTOR_CONTEXT", "0"))
CTX_WAIT = float(os.environ.get("LESSONS_SELECTOR_CONTEXT_WAIT", "8"))
CTX_MARGIN = 1024                  # the user turn, the answer, and slack for the estimate
YIELDING = {"warm", "phase", "rebuild"}
_ctx = {"loaded": 0, "in_flight": 0, "calls": 0, "urgent": 0, "waiting": 0, "ratio": 3.2, "refused": 0}
_ctx_cond = threading.Condition()


def context_budget() -> int:
    return CTX_OVERRIDE or _ctx["loaded"]


def _estimate(system: str, umsg: str) -> int:
    return int((len(system) + len(umsg)) / _ctx["ratio"]) + CTX_MARGIN


def _admit(tokens: int, purpose: str, wait: float) -> bool:
    """Reserve room for a call of about `tokens`. A yielding call (warm-up, phase lookup) starts only when nothing else
    runs or waits. An urgent call (prompt, recall) waits up to `wait` seconds for the other urgent calls (CONCURRENCY)
    and for context room, but never for a yielding call: a 24 s write warm-up must not push a prompt to the fallback.
    Nothing in flight always admits: a lone call too big for the budget still gets its own try."""
    budget = context_budget()
    urgent = purpose not in YIELDING
    deadline = time.time() + wait
    with _ctx_cond:
        if not budget:
            _ctx["in_flight"] += tokens
            _ctx["calls"] += 1
            _ctx["urgent"] += urgent
            return True
        if urgent:
            _ctx["waiting"] += 1
        try:
            while True:
                room = _ctx["calls"] == 0 or _ctx["in_flight"] + tokens <= budget
                if urgent:
                    fits = room and _ctx["urgent"] < CONCURRENCY
                else:
                    fits = _ctx["calls"] == 0 and _ctx["waiting"] == 0
                if fits:
                    _ctx["in_flight"] += tokens
                    _ctx["calls"] += 1
                    _ctx["urgent"] += urgent
                    return True
                left = deadline - time.time()
                if not urgent or left <= 0:
                    _ctx["refused"] += 1
                    return False
                _ctx_cond.wait(left)
        finally:
            if urgent:
                _ctx["waiting"] -= 1


def _release(tokens: int, purpose: str) -> None:
    with _ctx_cond:
        _ctx["in_flight"] = max(0, _ctx["in_flight"] - tokens)
        _ctx["calls"] = max(0, _ctx["calls"] - 1)
        if purpose not in YIELDING:
            _ctx["urgent"] = max(0, _ctx["urgent"] - 1)
        _ctx_cond.notify_all()


def _learn_ratio(chars: int, prompt_tokens) -> None:
    """Characters per token from a real call, so the estimate follows the index as it grows."""
    if prompt_tokens and chars > 1000:
        _ctx["ratio"] = max(2.0, min(6.0, chars / prompt_tokens))


_peer_up = None                 # set_remote(fn, up=fn): () -> False while the sync loop cannot reach the peer


def set_remote(fn, up=None) -> None:
    """fn(body) asks the peer to select. up(), when given, is the sync loop's view of that peer: it reaches the peer
    over the same transport every SYNC_EVERY seconds in the background (retrying with a growing wait), so while it
    says the peer is away no prompt spends its time finding that out again."""
    global _remote, _peer_up
    _remote, _peer_up = fn, up


def peer_reachable() -> bool:
    try:
        return _peer_up is None or bool(_peer_up())
    except Exception:  # noqa: BLE001  no opinion is not a reason to stop delegating
        return True


def delegating() -> bool:
    """True while selection goes to the VIA peer; False with no peer, for a while after the peer failed, or while
    the sync loop cannot reach it."""
    return bool(VIA and _remote) and time.time() >= _via["down_until"] and peer_reachable()


def _claim_peer() -> bool:
    """Whether this call may ask the peer. While it answers, every call may. While it is failing, one call at a time
    probes it and the rest go straight on: on 2026-12-09, right after a restart, 17 calls were already waiting on a
    peer that timed out, and each one waited the whole timeout (10 to 14 s) for nothing."""
    with _via_lock:
        if not delegating() or (_via["streak"] and _via["inflight"]):
            return False
        _via["inflight"] += 1
        return True


def _release_peer() -> None:
    with _via_lock:
        _via["inflight"] = max(0, _via["inflight"] - 1)


def _delegate(situation: str, limit: int | None, context: str | None, timeout: float | None, kind: str | None,
              purpose: str) -> tuple[bool, list[str] | None]:
    """(True, ids) when the peer answered; ids None means its box could not decide, which is an answer here too
    (the box is the same one). (False, None) when the peer could not be reached: select on this server instead."""
    t0 = time.perf_counter()
    try:
        r = _remote({"situation": situation, "limit": limit, "context": context, "timeout": timeout, "kind": kind,
                     "purpose": purpose})
    except Exception as e:  # noqa: BLE001
        streak = _via["streak"] + 1
        _via.update(failed=_via["failed"] + 1, last_error=f"{type(e).__name__}: {e}"[:200], streak=streak,
                    down_until=time.time() + min(VIA_RETRY_MAX_S, VIA_RETRY_S * 2 ** min(streak - 1, 10)))
        if events:
            events.emit("selector.via", ok=False, peer=VIA, purpose=purpose, error=_via["last_error"], fallback="direct",
                        ms=round((time.perf_counter() - t0) * 1000))
        return False, None
    ids = r.get("ids") if isinstance(r, dict) else None
    ids = None if ids is None else [str(i)[:8] for i in ids][:(limit or MAX_PICKS)]
    _via.update(ok=_via["ok"] + 1, down_until=0.0, streak=0,
                undecided_until=time.time() + VIA_UNDECIDED_S if ids is None else 0.0)
    if events:
        events.emit("selector.via", ok=True, peer=VIA, purpose=purpose, ids=ids, ms=round((time.perf_counter() - t0) * 1000))
    return True, ids


def _key(m: dict | None = None) -> str:
    try:
        with open((m or current())["key_file"]) as fh:   # read on every call: an unclosed handle per prompt adds up
            return fh.read().strip()
    except OSError:
        return ""


def _eligible(l: dict) -> bool:
    """Notes are left out on purpose: they are session carry-over, they are the largest records, and they were the
    top cosine match 21 times on 2026-09-09."""
    if l.get("kind") == "note" or l.get("status") != "active":
        return False
    # the same bar session start uses: a memory contradicted below it must stop reaching prompts too, or
    # feedback only ever changes the start block (found 2026-09-10: the index took every active memory)
    return float(l.get("confidence") if l.get("confidence") is not None else 0.5) >= MIN_CONF or bool(l.get("pinned"))


def _line(l: dict) -> str:
    return (f"[{l['id'][:8]}] ({l.get('kind')}, {l.get('scope')}) "
            f"WHEN: {(l.get('trigger') or '')[:TRIGGER_CHARS]}\n"
            f"     DO: {(l.get('rule') or '')[:RULE_CHARS]}")


def _by_age(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda l: (l.get("created_at") or "", str(l["id"])))


def build_index(rows: list[dict]) -> str:
    """rows: the store's own lesson dicts. Sorted by id: the order a freshly compacted live index has, so the eval
    (which imports this) scores what the model reads. Keep the id order: oldest-first scored 37/49 against 40/49 on
    eval/cases.json (swift-qwen3.8-27b, 2026-09-15), with recall 28 against 31 and one invented id (a near-copy of
    a real one, two digits swapped); sorted ids apparently help the model copy an id exactly."""
    return "\n".join(sorted(_line(l) for l in rows if _eligible(l)))


# The index is append-only between compactions, so the serving model's prompt cache survives a write.
# Before 2026-09-15 lines were sorted by memory id (random), so each new or replaced memory landed at a random
# position and everything after it had to be prefilled again: every write rebuild cost a 16-52s warm-up on the box
# (logs/events.jsonl, reason=write), and in the LM Studio log a rebuild showed as a slot match of only 19-38%. Now a
# new memory goes at the end (id order resumes at the next compaction); a removed or changed one keeps its old line until the stale share passes
# COMPACT_STALE, and a pick of such a line is resolved to the memory's current version (resolve_picks).
ORDER_FILE = os.environ.get("LESSONS_SELECTOR_ORDER_FILE", "/data/selector-order.json")
COMPACT_STALE = float(os.environ.get("LESSONS_SELECTOR_COMPACT_STALE", "0.10"))
_order: dict = {"entries": None, "sorted": 0, "eligible": set(), "full": {}, "stale": 0, "appended": 0,
                "compacted": False}


def _load_order() -> tuple[list[dict], int] | None:
    try:
        with open(ORDER_FILE) as fh:
            d = json.load(fh)
        if d.get("trigger_chars") == TRIGGER_CHARS and d.get("rule_chars") == RULE_CHARS:
            return d["entries"], int(d.get("sorted", len(d["entries"])))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_order(entries: list[dict], sorted_n: int) -> None:
    try:
        tmp = ORDER_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"trigger_chars": TRIGGER_CHARS, "rule_chars": RULE_CHARS, "sorted": sorted_n,
                       "entries": entries}, fh)
        os.replace(tmp, ORDER_FILE)
    except OSError:
        pass                                   # no writable data dir (tests, eval): the order lives in memory only


def ordered_index(rows: list[dict]) -> str:
    """The live index: the id-sorted part from the last compaction, then memories added since, in the order they
    arrived. Compacted (re-sorted, stale lines dropped) once stale lines plus the unsorted tail pass COMPACT_STALE of
    the index: an unsorted index costs pick quality (see build_index), an unbounded tail would become one."""
    fresh = _by_age([l for l in rows if _eligible(l)])
    current = {str(l["id"]): _line(l) for l in fresh}
    with _lock:
        entries, sorted_n = _order["entries"], _order.get("sorted", 0)
    if entries is None:
        loaded = _load_order()
        entries, sorted_n = loaded if loaded else (None, 0)
    compacted, appended = False, 0
    if entries is None:
        entries, compacted = [], True
    known = {e["id"] for e in entries}
    new = [{"id": i, "line": t} for i, t in current.items() if i not in known]
    stale = [e for e in entries if current.get(e["id"]) != e["line"]]
    # still active but no longer eligible (contradicted below MIN_CONF): the model must stop seeing it now, whatever
    # that costs the cache. Replaced and deleted memories can wait: a pick of their line resolves to the current one.
    active = {str(l["id"]) for l in rows if l.get("status") == "active"}
    demoted = any(e["id"] in active and e["id"] not in current for e in entries)
    size = lambda es: sum(len(e["line"]) for e in es)  # noqa: E731
    total = size(entries) + size(new)
    unsorted = size(entries[sorted_n:]) + size(new)
    if compacted or demoted or (total and size(stale) + unsorted > COMPACT_STALE * total):
        entries = sorted(({"id": i, "line": t} for i, t in current.items()), key=lambda e: e["line"])
        sorted_n, compacted, stale = len(entries), True, []
    elif new:
        entries, appended = entries + new, len(new)
    with _lock:
        changed = entries != _order["entries"]
        _order.update(entries=entries, sorted=sorted_n, eligible={i[:8] for i in current},
                      full={e["id"][:8]: e["id"] for e in entries}, stale=len(stale), appended=appended,
                      compacted=compacted)
    if changed:
        _save_order(entries, sorted_n)
    return "\n".join(e["line"] for e in entries)


def resolve_picks(picked: list[str], successor) -> list[str]:
    """Picks from a stale line: a memory replaced since the index was last compacted resolves to its current version
    when that is in the index-eligible set; a deleted one is dropped. `successor(full_id)` follows
    superseded_by (server.current_version)."""
    with _lock:
        eligible, full = set(_order["eligible"]), dict(_order["full"])
    if not eligible:
        return picked
    out = []
    for p in picked:
        # an id with no line in the index is left for the caller to check against the store, as before
        q = p if p in eligible or p not in full else None
        if q is None and p in full:
            try:
                nxt = successor(full[p])
            except Exception:  # noqa: BLE001
                nxt = None
            q = nxt[:8] if nxt and nxt[:8] in eligible else None
        if q and q not in out:
            out.append(q)
    return out


def box_state() -> dict:
    """up, reason, since, and `outage`: when the current outage began (0 while up), so callers can do something once
    per outage."""
    return dict(_box)


def _set_box(up: bool, reason: str = "") -> None:
    if up == _box["up"]:
        _box["reason"] = reason or _box["reason"]
        return
    _box.update(up=up, reason=reason, since=time.time(), outage=0.0 if up else time.time())
    if events:
        events.emit("selector.box", state="up" if up else "down", reason=reason[:200], model=current()["name"])
    if not up:
        _failover_soon(reason)
    if up:
        _breaker.update({"fails": 0, "open_until": 0.0})
        mark_stale()                       # rebuild and warm right away, the box probably lost its cache


def _host_port(m: dict | None = None) -> tuple[str, int]:
    from urllib.parse import urlparse
    u = urlparse((m or current())["url"])
    return u.hostname or "127.0.0.1", u.port or (443 if u.scheme == "https" else 80)


def reachable(m: dict | None = None) -> bool:
    """A TCP connect with a short timeout: tells a box that is off or asleep (connect hangs) from one that answers."""
    try:
        with socket.create_connection(_host_port(m), timeout=CONNECT_TIMEOUT):
            return True
    except OSError:
        return False


def check_model(m: dict) -> tuple[bool, str]:
    """Could this model answer now? (up, reason). A cheap GET, never a model call. Its only state is the loaded context
    length LM Studio reports, which sizes how many selections may run at once (_admit)."""
    if not reachable(m):
        return False, "unreachable"
    if m["provider"] == "anthropic":
        # a hosted API has no "model loaded" state; without a key every call fails, so that counts as down
        return (True, "") if (_key(m) or os.environ.get("ANTHROPIC_API_KEY")) else (False, "no API key")
    key = _key(m)
    headers = {"Authorization": "Bearer " + key} if key else {}
    base = m["url"].rsplit("/v1", 1)[0]
    try:                                   # LM Studio's own API says which models are loaded, not just installed
        with urllib.request.urlopen(urllib.request.Request(base + "/api/v0/models", headers=headers), timeout=5) as r:
            listed = [x for x in json.loads(r.read().decode()).get("data", []) if x.get("type") in (None, "llm", "vlm")]
        loaded = [x.get("id") for x in listed if x.get("state") == "loaded"]
        if not loaded:
            return False, "no model loaded"
        ctx = [x.get("loaded_context_length") for x in listed if x.get("state") == "loaded"
               and x.get("id") in (m["model"], loaded[0]) and x.get("loaded_context_length")]
        if ctx and m is current():
            _ctx["loaded"] = int(ctx[0])
        # With one model configured, any loaded model serves (LM Studio answers under the requested name). With a
        # list, a fallback must be the model named, or the list would switch to a model that isn't what it says.
        if len(MODELS) > 1 and m["model"] not in loaded:
            return False, f"{m['model']} not loaded"
        return True, ""
    except Exception:  # noqa: BLE001  not LM Studio: try the standard model list
        pass
    try:
        with urllib.request.urlopen(urllib.request.Request(m["url"] + "/models", headers=headers), timeout=5) as r:
            ids = [x.get("id") for x in json.loads(r.read().decode()).get("data", [])]
        if len(MODELS) > 1 and ids and m["model"] not in ids:
            return False, f"{m['model']} not offered"
        return True, ""
    except Exception as e:  # noqa: BLE001  some servers list nothing: reachable is the best we can say
        return True, f"probe: {type(e).__name__}"


def probe() -> bool:
    """Is the serving model up? When it is not and the list has others, move to the first one that is."""
    _box["checked"] = time.time()
    up, reason = check_model(current())
    _set_box(up, reason)
    return up


def unloaded(reason: str) -> bool:
    """Is the box's only problem that nothing is loaded? Both wordings come from check_model()."""
    return reason == "no model loaded" or reason.endswith(" not loaded")


def wake() -> bool:
    """A box that answers but holds no model: request a completion so it JIT-loads one, then re-probe. Background
    only (it can block for minutes), rate-limited, and it never touches the breaker: a failed wake leaves the box
    exactly as down as it already was."""
    if not WAKE_ENABLED or _box["up"] or not unloaded(_box["reason"]) or time.time() - _box["woke"] < WAKE_EVERY:
        return False
    m = current()
    if m["provider"] == "anthropic" or not reachable(m):
        return False
    _box["woke"] = time.time()
    t0 = time.perf_counter()
    got = _post("reply with the word ok", "wake", WAKE_TIMEOUT, m) is not None
    if events:
        events.emit("selector.box", state="wake", ok=got, model=m["name"],
                    ms=round((time.perf_counter() - t0) * 1000))
    return got and probe()


def _warm_model(m: dict) -> bool:
    """Prefill the current index on `m` before it takes traffic, so no live prompt pays that model's cold start."""
    with _lock:
        text = _cache["text"]
    return True if not text else _post(text, "warmup: reply NONE", 60, m) is not None


def _switch(i: int, reason: str) -> None:
    old = current()
    _active.update(i=i, since=time.time())
    _breaker.update({"fails": 0, "open_until": 0.0})
    _box.update(up=True, reason="", since=time.time(), outage=0.0)
    if events:
        events.emit("selector.model", state="switch", from_model=old["name"], to_model=current()["name"],
                    position=i, reason=reason[:200])


def failover(reason: str, failed: dict | None = None) -> bool:
    """The serving model (`failed`) is down: take the first other model in the list that answers a warm-up.
    False if none. Several triggers can fire at once (a probe, a prompt, the breaker): they queue on one lock, and
    whoever comes second finds the switch already made."""
    if len(MODELS) < 2:
        return False
    failed = failed or current()
    if not _switch_lock.acquire(timeout=120):
        return False
    try:
        if current() is not failed:
            return _box["up"]
        for i, m in enumerate(MODELS):
            if m is failed:
                continue
            up, why = check_model(m)
            if up and _warm_model(m):
                _switch(i, f"failover: {reason}")
                return True
            if events:
                events.emit("selector.model", state="skip", model=m["name"], reason=(why or "warm-up failed")[:200])
        return False
    finally:
        _switch_lock.release()


def promote_check(force: bool = False) -> bool:
    """While a lower model serves, now and then see whether one above it is back, and move up to the best one that
    answers a warm-up. Returns True when it switched."""
    i = _active["i"]
    if i == 0 or not (force or time.time() - _active["promote_checked"] >= PROMOTE_EVERY):
        return False
    _active["promote_checked"] = time.time()
    if not _switch_lock.acquire(blocking=False):
        return False
    try:
        for j in range(i):
            up, _ = check_model(MODELS[j])
            if up and _warm_model(MODELS[j]):
                _switch(j, "a model higher in the list is back")
                return True
        return False
    finally:
        _switch_lock.release()


def _failover_soon(reason: str) -> None:
    """Failover probes and warms, which takes seconds: never on the thread of a prompt waiting for an answer."""
    if len(MODELS) > 1:
        threading.Thread(target=failover, args=(reason, current()), name="selector-failover", daemon=True).start()


def index_status() -> dict:
    age = time.time() - _cache["built"] if _cache["built"] else None
    m = current()
    return {"enabled": ENABLED, "provider": m["provider"], "url": m["url"], "model": m["model"], "active": _active["i"],
            "active_for_s": round(time.time() - _active["since"]), "config_error": CONFIG_ERROR,
            "models": [{"name": x["name"], "provider": x["provider"], "model": x["model"], "url": x["url"]} for x in MODELS],
            "have_key": bool(_key()),
            "domain_models": {dom: [{"name": x["name"], "provider": x["provider"], "model": x["model"],
                                     "have_key": bool(_key(x)) or (x["provider"] == "anthropic"
                                                                   and bool(os.environ.get("ANTHROPIC_API_KEY"))),
                                     "fails": _dom_breaker.get(x["name"], {}).get("fails", 0),
                                     "breaker_open_for_s": max(0, round(_dom_breaker.get(x["name"], {}).get("open_until", 0) - time.time())),
                                     "last_error": _dom_breaker.get(x["name"], {}).get("last_error", "")}
                                    for x in ms] for dom, ms in DOMAIN_MODELS.items()},
            "records": _cache["n"], "age_s": round(age) if age is not None else None,
            "ttl_s": INDEX_TTL, "last_error": _last_error, "prompt_timeout_s": PROMPT_TIMEOUT,
            "breaker_open_for_s": max(0, round(_breaker["open_until"] - time.time())),
            "consecutive_failures": _breaker["fails"], "box_up": _box["up"], "box_reason": _box["reason"],
            "context": {"budget": context_budget(), "in_flight": _ctx["in_flight"], "calls": _ctx["calls"], "urgent": _ctx["urgent"],
                        "concurrency": CONCURRENCY, "waiting": _ctx["waiting"],
                        "refused": _ctx["refused"], "chars_per_token": round(_ctx["ratio"], 2)},
            "via": {"peer": VIA, "delegating": delegating(), "ok": _via["ok"], "failed": _via["failed"],
                    "last_error": _via["last_error"]} if VIA else None,
            "box_since_s": round(time.time() - _box["since"])}


def _system(loader) -> str | None:
    """Cached so the serving model can reuse its prefix. Rebuilt on a timer, never per write."""
    with _lock:
        if _cache["text"] and (time.time() - _cache["built"]) < INDEX_TTL:
            return _cache["text"]
    t0 = time.perf_counter()
    prev_age = round(time.time() - _cache["built"]) if _cache["built"] else None
    try:
        rows = loader()
    except Exception as e:
        globals()["_last_error"] = f"index load failed: {e}"
        if events:
            events.emit("selector.index_build", ok=False, error=_last_error)
        return None
    index = ordered_index(rows)
    if not index:
        return None
    text = PROMPT.replace("{index}", index).replace("{max_picks}", str(MAX_PICKS))
    n = index.count("\n[") + 1
    import hashlib
    with _lock:
        changed = text != _cache["text"]
        _cache.update({"text": text, "built": time.time(), "n": n,
                       "sha1": hashlib.sha1(text.encode()).hexdigest()[:12]})
    if events:
        events.emit("selector.index_build", ok=True, records=n, chars=len(text), tok_est=len(text) // 4,
                    ms=round((time.perf_counter() - t0) * 1000), previous_age_s=prev_age, ttl_s=INDEX_TTL,
                    changed=changed, **_order_stats())
    return text


def _order_stats() -> dict:
    return {"stale_lines": _order["stale"], "appended": _order["appended"], "compacted": _order["compacted"],
            "unsorted_tail": len(_order["entries"] or []) - _order.get("sorted", 0)}


def invalidate() -> None:
    with _lock:
        _cache.update({"text": None, "built": 0.0, "n": 0})
    _dom_cache.clear()


# A write marks the index stale; the keeper rebuilds it, warms the new text on the box, and only then swaps it in.
# Before 2026-09-11 the index was rebuilt only on the INDEX_TTL timer, so a memory recorded or corrected mid-session
# could not be selected for up to 15 minutes, and a contradicted one kept being offered for as long. Swapping only
# after the warm-up keeps the cost off live prompts. An integration test found it (tests/integration/test_api.py).
_stale = threading.Event()
_rebuild_since: dict = {}          # when a deferred rebuild first yielded (see _rebuild_now)


def mark_stale() -> None:
    _stale.set()
    for c in list(_dom_cache.values()):
        c["stale"] = True


def _rebuild_now(loader) -> None:
    rows = loader()
    index = ordered_index(rows)
    if not index:
        return
    text = PROMPT.replace("{index}", index).replace("{max_picks}", str(MAX_PICKS))
    with _lock:
        if text == _cache["text"]:
            _cache["built"] = time.time()
            return
    import hashlib
    t0 = time.perf_counter()
    warmed = False
    if not delegating():
        tokens = _estimate(text, "warmup: reply NONE")
        waited = time.time() - _rebuild_since.get("t", time.time())
        lane = "rebuild" if waited < 60 else "prompt"
        if not _admit(tokens, lane, 0 if waited < 60 else CTX_WAIT):
            _rebuild_since.setdefault("t", time.time())
            mark_stale()                   # retried by the keeper after REBUILD_DELAY
            if events:
                events.emit("selector.index_build", ok=False, reason="write", skipped="context_full", deferred_s=round(waited))
            return
        _rebuild_since.pop("t", None)
        try:
            warmed = _post(text, "warmup: reply NONE", 60) is not None
        finally:
            _release(tokens, lane)
    with _lock:
        _cache.update({"text": text, "built": time.time(), "n": index.count("\n[") + 1,
                       "sha1": hashlib.sha1(text.encode()).hexdigest()[:12]})
    if events:
        events.emit("selector.index_build", ok=True, records=_cache["n"], chars=len(text), tok_est=len(text) // 4,
                    reason="write", warmed=warmed, ms=round((time.perf_counter() - t0) * 1000), changed=True,
                    **_order_stats())


def _post(system: str, umsg: str, timeout: float, m: dict | None = None) -> str | None:
    """One chat call with an explicit system text; None on any failure. Used to warm a new index before it is live."""
    try:
        return _chat(system, umsg, 8, timeout, m)["text"]
    except Exception:  # noqa: BLE001
        return None


class ChatError(Exception):
    """A failed model call. `detail` carries the server's own words: LM Studio says "No models loaded" in the body."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


def _chat(system: str, umsg: str, max_tokens: int, timeout: float, m: dict | None = None) -> dict:
    """One selection call: {text, model, prompt_tokens, completion_tokens, cached_tokens}. `m` defaults to the model
    serving now. The system text is the index and never changes between calls, so it is what every provider caches."""
    m = m or current()
    return (_chat_anthropic if m["provider"] == "anthropic" else _chat_openai)(system, umsg, max_tokens, timeout, m)


def _chat_openai(system: str, umsg: str, max_tokens: int, timeout: float, m: dict) -> dict:
    body = {"model": m["model"], "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         # No SCOPE line. Measured 2026-09-10: sending one turns scope into a filter,
                         # and a mobile-app iOS task asked from a monorepo terminal returned NONE instead
                         # of the build-number lesson. Each record carries its scope in the index, and
                         # dropping the line cost nothing on the in-scope cases.
                         # Context and kind go in the user turn, never the system prompt, so the cached
                         # prefix is shared by every call whatever it asks for.
                         {"role": "user", "content": umsg}]}
    body.update(m["extra_body"])
    if "max_completion_tokens" in m["extra_body"]:     # OpenAI reasoning models take this instead, and reject both
        body.pop("max_tokens", None)
    headers = {"Content-Type": "application/json"}
    key = _key(m)
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(m["url"] + "/chat/completions", data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
    except Exception as e:
        detail = ""
        if hasattr(e, "read"):
            try:
                detail = e.read().decode()[:300]
            except Exception:  # noqa: BLE001
                pass
        raise ChatError(f"{type(e).__name__}: {e}", detail) from e
    usage = d.get("usage") or {}
    return {"text": d["choices"][0]["message"].get("content") or "", "model": d.get("model") or m["model"],
            "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
            "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens")}


_anthropic_clients: dict = {}


def _chat_anthropic(system: str, umsg: str, max_tokens: int, timeout: float, m: dict) -> dict:
    import anthropic                               # only this provider needs the SDK; hosts running tests may lack it
    key = _key(m) or None                          # None: the SDK falls back to ANTHROPIC_API_KEY
    client = _anthropic_clients.get((m["url"], key))
    if client is None:
        # no SDK retries: a slow or failing call must reach the breaker, not stall a prompt for minutes
        client = _anthropic_clients[(m["url"], key)] = anthropic.Anthropic(api_key=key, base_url=m["url"], max_retries=0)
    params = {"model": m["model"], "max_tokens": max_tokens,
              "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
              "messages": [{"role": "user", "content": umsg}]}
    if m.get("effort"):
        # 2026-12-10, work sessions on claude-haiku-5-5: with thinking off it answered NONE on 23 of 38 live prompts,
        # missed a rule the pending question named outright, and sometimes answered in prose
        # or with 6-char ids. Replaying the same 38 with adaptive thinking at effort low: 3 NONE, 0 malformed, the
        # rule picked 6 of 6 times, p50 2.7 s, max 5.2 s, ~370 output tokens.
        # room for the thinking before the ids: a cut-off answer has no ids and counts as a failure
        room = {"low": 2048, "medium": 4096, "high": 8192}[m["effort"]]
        params.update(max_tokens=max(max_tokens, room), thinking={"type": "adaptive"},
                      output_config={"effort": m["effort"]})
    elif m["model"].startswith("claude-fable"):
        # thinking is always on for these and "disabled" is a 400: give it room, keep it short
        params.update(max_tokens=max(max_tokens, 2048), output_config={"effort": "low"})
    else:
        # a list of ids needs no reasoning, and with thinking on (Opus 5's default) 48 tokens would be spent on it
        params["thinking"] = {"type": "disabled"}
    try:
        msg = client.with_options(timeout=timeout).messages.create(**params)
    except anthropic.APIStatusError as e:
        raise ChatError(f"{type(e).__name__}: HTTP {e.status_code}", str(e.message)[:300]) from e
    except anthropic.APIConnectionError as e:       # includes timeouts
        raise ChatError(f"{type(e).__name__}: {e}") from e
    if msg.stop_reason == "refusal":                # not "nothing relevant": the model did not answer
        raise ChatError("refusal", str(getattr(msg, "stop_details", "") or "")[:300])
    u = msg.usage
    cached = u.cache_read_input_tokens or 0
    return {"text": "".join(b.text for b in msg.content if b.type == "text"), "model": msg.model or m["model"],
            "prompt_tokens": (u.input_tokens or 0) + cached + (u.cache_creation_input_tokens or 0),
            "completion_tokens": u.output_tokens, "cached_tokens": cached}


# How CONTEXT is sent. "always" (the original): TASK then CONTEXT. On 2026-09-11 "follow feature implementation flow"
# got three llm-eval memories because the last reply talked about evals, and not the feature-flow memory the TASK
# names; without CONTEXT it picked exactly that one. "vague": CONTEXT only when the TASK needs resolving.
# "last": CONTEXT first and the TASK restated last. Eval 2026-09-11 (48 cases): always 41, vague 42 (all REAL cases),
# last 37. Default: vague.
CTX_MODE = os.environ.get("LESSONS_SELECTOR_CTX_MODE", "vague")
VAGUE = re.compile(r"\b(it|its|this|that|these|those|them|same|again|continue|go ahead|do it|yes|yeah|ok|okay|sure|"
                   r"above|previous|prev|there|here|finish|next|one|ones|both|all of|rest|"
                   # corrections point back at what the session just did: "you should check yourself"
                   r"yourself|you should|did you|didn'?t you|why did|why didn'?t|instead|wrong)\b", re.I)


def vague(task: str) -> bool:
    """A TASK that cannot be read without knowing what came before: short, or pointing back at something."""
    words = re.findall(r"[A-Za-z0-9/._-]+", task)
    return len(words) <= 3 or bool(VAGUE.search(task))


# Tell a domain's own model which memories the session was already shown. Measured 2026-12-15..22 on the work model:
# 207 of 508 prompts printed nothing, because every pick was one the prompt hook then dropped as already shown, and
# 74% of answers filled all 3 slots. In the user turn, not the system prompt: the cached index prefix stays the same.
GIVEN = os.environ.get("LESSONS_SELECTOR_GIVEN", "1").strip().lower() not in ("", "0", "false", "no")
GIVEN_MAX = 150                 # newest kept; 8 characters each


def user_message(task: str, context: str | None = None, kind: str | None = None, given: list[str] | None = None) -> str:
    """The user turn. Imported by eval/run_eval.py: the eval scored a system nobody ran twice already, once
    through a copied prompt and once through a copied index builder."""
    ctx = context.strip()[:1800] if context and context.strip() else ""
    if CTX_MODE == "vague" and not vague(task):
        ctx = ""
    if ctx and CTX_MODE == "last":
        msg = (f"CONTEXT (only to resolve what the TASK refers to; never select for it):\n{ctx}\n\n"
               f"TASK (select memories for this): {task[:1500]}")
    else:
        msg = f"TASK: {task[:1500]}"
        if ctx:
            msg += f"\n\nCONTEXT (only to resolve what the TASK refers to):\n{ctx}"
    if kind:
        msg += f"\n\nONLY memories of kind: {kind}"
    if given:
        msg += ("\n\nALREADY SHOWN to this session, never pick these again; pick others only if they fit the TASK as well, "
                "otherwise answer NONE: " + ", ".join(given))
    return msg


def select(situation: str, scopes: list[str], loader, limit: int | None = None, context: str | None = None,
           timeout: float | None = None, kind: str | None = None, purpose: str = "recall",
           delegate: bool = True, domain: str | None = None, domain_loader=None,
           given: list[str] | None = None) -> list[str] | None:
    """Return chosen 8-char id prefixes, [] for 'nothing relevant', or None meaning 'could not decide',
    which the caller must treat as a signal to fall back to cosine. The distinction matters: [] is an
    answer, None is an outage.

    `domain` is the calling session's domain (scopes.json). When the shared chain cannot decide and that domain has
    models of its own (`domains` in the model list), they answer instead, from an index of that domain's and global
    memories only (`domain_loader`), so other projects' memories never reach that domain's API. `given`: ids the
    session was already shown, oldest first; the domain's model is told to leave them out, and they are dropped."""
    t0 = time.time()
    out = _select_shared(situation, scopes, loader, limit, context, timeout, kind, purpose, delegate)
    if out is not None or not ENABLED or not situation.strip() or not domain or not DOMAIN_MODELS.get(domain) \
            or purpose in BACKGROUND or purpose in YIELDING:
        return out
    left = (timeout or TIMEOUT) - (time.time() - t0)
    return _select_domain(domain, situation, domain_loader or loader, limit, context, max(DOMAIN_MIN_S, left), kind,
                          purpose, given)


def _parse_ids(text: str, limit: int | None) -> list[str] | None:
    """Ids picked, [] for NONE, or None when the answer is neither (prose, PR numbers): not an answer, so the caller
    falls back instead of treating it as "nothing applies" (2026-12-10: Haiku replied "The task is vague ..." and
    "3576,3547,3548,3543", and both were counted as NONE)."""
    ids = list(dict.fromkeys(re.findall(r"\b[0-9a-f]{8}\b", text)))[:(limit or MAX_PICKS)]
    if ids:
        return ids
    return [] if re.search(r"\bNONE\b", text, re.I) else None


# Domain-only models (see split_models). Hosted APIs: no box, no context admission, no warm-up; each model has its own
# breaker, and the index is that domain's memories plus global ones, rebuilt after writes at most every
# DOMAIN_REBUILD_S so the API's prompt cache is not rewritten on every recorded memory.
DOMAIN_MIN_S = float(os.environ.get("LESSONS_SELECTOR_DOMAIN_MIN", "6"))
DOMAIN_REBUILD_S = float(os.environ.get("LESSONS_SELECTOR_DOMAIN_REBUILD", "120"))
_dom_cache: dict = {}            # domain -> {"text", "built", "n", "sha1", "stale"}
_dom_breaker: dict = {}          # model name -> {"fails", "open_until", "last_error"}


def _domain_system(domain: str, loader) -> str | None:
    c = _dom_cache.get(domain) or {}
    age = time.time() - c.get("built", 0.0)
    if c.get("text") and age < INDEX_TTL and not (c.get("stale") and age >= DOMAIN_REBUILD_S):
        return c["text"]
    try:
        rows = loader()
    except Exception as e:  # noqa: BLE001
        if events:
            events.emit("selector.index_build", ok=False, domain=domain, error=f"index load failed: {e}")
        return c.get("text")
    index = build_index(rows)
    if not index:
        return None
    import hashlib
    text = PROMPT.replace("{index}", index).replace("{max_picks}", str(MAX_PICKS))
    _dom_cache[domain] = {"text": text, "built": time.time(), "n": index.count("\n[") + 1, "stale": False,
                          "sha1": hashlib.sha1(text.encode()).hexdigest()[:12]}
    if events:
        events.emit("selector.index_build", ok=True, domain=domain, records=_dom_cache[domain]["n"], chars=len(text),
                    tok_est=len(text) // 4, changed=text != c.get("text"))
    return text


def _select_domain(domain: str, situation: str, loader, limit, context, timeout: float, kind, purpose, given=None):
    system = _domain_system(domain, loader)
    if not system:
        return None
    # only ids this index holds: the rest mean nothing to the model
    given = [i for i in dict.fromkeys(str(x)[:8] for x in given or []) if i in system][-GIVEN_MAX:] if GIVEN else []
    umsg = user_message(situation, context, kind, given)
    t0 = time.perf_counter()
    for m in DOMAIN_MODELS.get(domain) or []:
        br = _dom_breaker.setdefault(m["name"], {"fails": 0, "open_until": 0.0, "last_error": ""})
        if time.time() < br["open_until"]:
            continue
        if m["provider"] == "anthropic" and not (_key(m) or os.environ.get("ANTHROPIC_API_KEY")):
            continue                               # listed but its key file not added yet: nothing to call
        left = timeout - (time.perf_counter() - t0)
        if left < 1:
            break
        try:
            d = _chat(system, umsg, 48, left, m)
        except Exception as e:  # noqa: BLE001
            detail = getattr(e, "detail", "")
            err = (f"{e}" if isinstance(e, ChatError) else f"{type(e).__name__}: {e}") + (f" | {detail}" if detail else "")
            br["fails"] += 1
            br["last_error"] = err
            if br["fails"] >= BREAKER_FAILS:
                br["open_until"] = time.time() + BREAKER_OPEN_S
            if events:
                events.emit("selector.call", ok=False, domain=domain, model=m["model"], model_name=m["name"],
                            provider=m["provider"], purpose=purpose, kind=kind, error=err[:300],
                            breaker_open=br["open_until"] > time.time(), ms=round((time.perf_counter() - t0) * 1000))
            continue
        out = _parse_ids(d["text"], limit)
        if out is None:
            if events:
                events.emit("selector.call", ok=False, domain=domain, model=m["model"], model_name=m["name"],
                            provider=m["provider"], purpose=purpose, kind=kind, error="no ids and no NONE in the answer",
                            raw=" ".join(d["text"].split())[:120], ms=round((time.perf_counter() - t0) * 1000))
            continue
        br.update(fails=0, open_until=0.0, last_error="")
        repeated = [i for i in out if i in given]           # told not to, but a repeat is dropped either way
        out = [i for i in out if i not in given]
        if events:
            events.emit("selector.call", ok=True, domain=domain, given=len(given), repeated=len(repeated), model=d["model"], provider=m["provider"],
                        model_name=m["name"], purpose=purpose, kind=kind, context_chars=len(context or ""),
                        user_msg=umsg, index_sha1=_dom_cache.get(domain, {}).get("sha1"),
                        ms=round((time.perf_counter() - t0) * 1000), prompt_tokens=d["prompt_tokens"],
                        completion_tokens=d["completion_tokens"], cached_tokens=d["cached_tokens"],
                        raw=" ".join(d["text"].split())[:120], ids=out)
        return out
    return None


def _select_shared(situation: str, scopes: list[str], loader, limit: int | None = None, context: str | None = None,
                   timeout: float | None = None, kind: str | None = None, purpose: str = "recall",
                   delegate: bool = True) -> list[str] | None:
    """The shared chain: the paired peer, then this server's own model list (failover between them)."""
    global _last_error
    if not ENABLED or not situation.strip():
        return None
    if delegate and purpose != "warm" and delegating():
        if time.time() < _via["undecided_until"]:      # the peer's box (ours too) could not decide a moment ago
            if events:
                events.emit("selector.via", ok=True, peer=VIA, purpose=purpose, ids=None, skipped="peer_undecided")
            return None
        if purpose == "prompt":
            timeout = min(timeout or PROMPT_TIMEOUT, VIA_PROMPT_S)
        if _claim_peer():                  # else the failing peer is being probed by another call: go on without it
            try:
                answered, ids = _delegate(situation, limit, context, timeout, kind, purpose)
            finally:
                _release_peer()
            if answered:
                return ids
    if purpose != "warm" and not _box["up"]:
        if events:
            events.emit("selector.call", ok=False, purpose=purpose, skipped="box_down", error=f"box down: {_box['reason']}")
        return None
    if purpose == "prompt" and time.time() - _box["checked"] > PROBE_EVERY_DOWN:
        _box["checked"] = time.time()
        if not reachable():                # 1.5s instead of the whole prompt timeout against a box that went to sleep
            _set_box(False, "unreachable")
            if events:
                events.emit("selector.call", ok=False, purpose=purpose, skipped="box_down", error="unreachable")
            return None
    if purpose != "warm" and time.time() < _breaker["open_until"]:
        if events:
            events.emit("selector.call", ok=False, purpose=purpose, skipped="breaker_open",
                        error=f"breaker open for {round(_breaker['open_until'] - time.time())}s after "
                              f"{_breaker['fails']} failures: {_last_error[:120]}")
        return None
    system = _system(loader)
    if not system:
        return None
    umsg = user_message(situation, context, kind)
    t0 = time.perf_counter()
    index_age = round(time.time() - _cache["built"]) if _cache["built"] else None
    m = current()
    tokens = _estimate(system, umsg)
    budget = timeout or TIMEOUT
    if not _admit(tokens, purpose, 0 if purpose in YIELDING else min(CTX_WAIT, budget / 2)):
        # local congestion, not a failing box: no breaker, no box state
        if events:
            events.emit("selector.call", ok=False, purpose=purpose, kind=kind, skipped="context_full",
                        error=f"no room in the loaded context: {_ctx['in_flight']} of {context_budget()} tokens in flight",
                        ms=round((time.perf_counter() - t0) * 1000))
        return None
    try:
        d = _chat(system, umsg, 48, max(1.0, budget - (time.perf_counter() - t0)), m)
        text = d["text"]
        _learn_ratio(len(system) + len(umsg), d.get("prompt_tokens"))
    except Exception as e:
        detail = getattr(e, "detail", "")
        err = f"{e}" if isinstance(e, ChatError) else f"{type(e).__name__}: {e}"
        err += f" | {detail}" if detail else ""
        _release(tokens, purpose)
        if purpose in BACKGROUND:
            # a background lookup (phase recall) never marks the box down or opens the breaker: on 2026-09-14 two
            # phase lookups timing out on a busy box opened the breaker and put every live session on the fallback
            if events:
                events.emit("selector.call", ok=False, model=m["model"], error=err, purpose=purpose, kind=kind,
                            ms=round((time.perf_counter() - t0) * 1000), timeout_s=timeout or TIMEOUT, background=True)
            return None
        _last_error = err
        if "No models loaded" in detail or "Connection refused" in str(e) or not reachable(m):
            _set_box(False, "no model loaded" if "No models loaded" in detail else "unreachable")
        _breaker["fails"] += 1
        if _breaker["fails"] >= BREAKER_FAILS and time.time() >= _breaker["open_until"]:
            _breaker["open_until"] = time.time() + BREAKER_OPEN_S
            if events:
                events.emit("selector.breaker", state="open", fails=_breaker["fails"], open_s=BREAKER_OPEN_S,
                            error=_last_error[:200], model=m["name"])
            _failover_soon(f"breaker open: {_last_error[:120]}")     # answering but failing: try the next model
        if events:
            events.emit("selector.call", ok=False, model=m["model"], error=_last_error, purpose=purpose, kind=kind,
                        ms=round((time.perf_counter() - t0) * 1000), timeout_s=timeout or TIMEOUT,
                        index_age_s=index_age)
        return None
    _release(tokens, purpose)
    if purpose not in BACKGROUND:              # a background success says nothing about the prompt path either
        _last_error = ""
        if _breaker["open_until"] and events:
            events.emit("selector.breaker", state="closed", after_fails=_breaker["fails"], by=purpose)
        _breaker.update({"fails": 0, "open_until": 0.0})
    out = _parse_ids(text, limit)
    if out is None:                    # answered, but not with ids or NONE: an outage for this prompt, not "nothing"
        if events:
            events.emit("selector.call", ok=False, model=m["model"], purpose=purpose, kind=kind,
                        error="no ids and no NONE in the answer", raw=" ".join(text.split())[:120],
                        ms=round((time.perf_counter() - t0) * 1000))
        return None
    if events:
        events.emit("selector.call", ok=True, model=d["model"], provider=m["provider"], model_name=m["name"], purpose=purpose, kind=kind,
                    context_chars=len(context or ""),
                    # The exact user turn, already redacted by the server. A preview is not enough: on
                    # 2026-09-10 a real wrong pick could not be replayed because the 240-char context preview
                    # cut off what the model had actually read. With this plus index_sha1, any live pick can
                    # be reproduced and turned into an eval case.
                    user_msg=umsg if purpose != "warm" else None,
                    index_sha1=_cache.get("sha1"),
                    ms=round((time.perf_counter() - t0) * 1000), index_age_s=index_age,
                    prompt_tokens=d["prompt_tokens"], completion_tokens=d["completion_tokens"],
                    cached_tokens=d["cached_tokens"], raw=" ".join(text.split())[:120], ids=out)
    return out


def warm(loader) -> None:
    """One tiny request with the real system prompt, so the serving model holds the prefix. Rebuilds the
    index first if it is due. Runs in the background; its whole purpose is that no user prompt ever pays the
    cold prefill, which measured 81.6s on 2026-09-19 against a 27.7k-token index (3.4s once the prefix is
    held). Nothing waits on this call, so it gets WARM_TIMEOUT rather than a live request's patience."""
    if delegating():
        return                             # the peer keeps the one index warm; a warm-up from here would evict it
    with _lock:
        due = not _cache["text"] or (time.time() - _cache["built"]) >= INDEX_TTL
    if due:
        with _lock:
            _cache["built"] = 0.0          # force _system() to rebuild rather than serve the stale text
    select("warmup: reply NONE", [], loader, limit=1, timeout=WARM_TIMEOUT, purpose="warm")


def start_keeper(loader) -> None:
    if not ENABLED:
        return

    def loop():
        time.sleep(5)                      # let the server finish starting
        while True:
            try:
                warm(loader)
            except Exception as e:  # noqa: BLE001
                if events:
                    events.emit("selector.warm", ok=False, error=f"{type(e).__name__}: {e}"[:300])
            # sleep until the next timed warm-up, or until a write makes the index stale
            deadline = time.time() + WARM_EVERY
            while time.time() < deadline:
                if _stale.wait(timeout=max(0.0, deadline - time.time())):
                    time.sleep(REBUILD_DELAY)
                    _stale.clear()
                    try:
                        _rebuild_now(loader)
                    except Exception as e:  # noqa: BLE001
                        if events:
                            events.emit("selector.index_build", ok=False, reason="write", error=f"{type(e).__name__}: {e}"[:300])

    threading.Thread(target=loop, name="selector-keeper", daemon=True).start()

    def probing():
        while True:
            time.sleep(PROBE_EVERY_UP if _box["up"] else PROBE_EVERY_DOWN)
            try:
                serving = current()
                if not probe() and not wake():
                    failover(_box["reason"], serving)   # still down: keep looking down the list, a cycle at a time
                promote_check()                   # serving a lower model: now and then look back up (PROMOTE_EVERY)
            except Exception as e:  # noqa: BLE001
                if events:
                    events.emit("selector.box", state="probe_error", reason=f"{type(e).__name__}: {e}"[:200])

    threading.Thread(target=probing, name="selector-probe", daemon=True).start()
