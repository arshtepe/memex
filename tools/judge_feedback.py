#!/usr/bin/env python3
"""Judge, after the fact, whether each memory shown to a session was any use, and feed that back.

Sessions were asked to report back with lesson_feedback and, over two days, never did: it is extra work that
nothing rewards. So this reads what they did instead. For every memory delivered at a prompt (logs/events.jsonl,
minus what the hook suppressed as already seen), it pulls the prompt, what the session did until the next human
message, and that message, then asks the LAN model for one verdict with a quote as evidence:

  followed              the session did what the memory says, or used its information     -> weak "helped"
  wrong_memory          it has nothing to do with what was asked or done                   -> weak "noise"
  contradicted          the user or the evidence showed the memory is wrong                -> weak "contradicted"
  should_have_followed  it applied and the session ignored it: a behaviour problem, the memory is fine -> report
  not_needed            on topic, but nothing in this exchange called for it                -> nothing

A quote must appear word for word in the transcript or it is discarded, so the judge cannot invent evidence.
Below MIN_CONFIDENCE nothing is written. Judged feedback is weaker than a session's own (see server
do_judged_feedback). Each delivery is judged once (state/judged.json).

    python3 judge_feedback.py                 # FORK (default): verdicts and proposals go to state/judge-fork/, nothing else
    python3 judge_feedback.py --validate      # agreement with hand labels in eval/judge_cases.json
    python3 judge_feedback.py --apply         # main flow; not used yet

Fork mode routes each verdict to where it could fix something, as files for a person to read:
  wrong_memory          -> proposed_eval_cases.json  a selector test case from the exact logged input; the memory is fine
  contradicted          -> review_queue.jsonl        supersede or correct the memory
  followed              -> would_apply.jsonl         the weak "helped" it would send
  should_have_followed  -> session_behaviour.jsonl   the memory was right and the session ignored it
  correction, no help   -> gap_candidates.jsonl      the user corrected the session and no delivered memory helped
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVENTS, HOOKS = os.path.join(ROOT, "logs", "events.jsonl"), os.path.join(ROOT, "logs", "hooks.jsonl")
STATE = os.path.join(ROOT, "state", "judged.json")
RESULTS = os.path.join(ROOT, "state", "judge-results.jsonl")
FORK = os.path.join(ROOT, "state", "judge-fork")
CORRECTION = re.compile(r"\b(you should (already )?know|should know|are you sure|why (did|didn'?t) you|you (didn'?t|did not)|"
                        r"not what i|that'?s wrong|it is wrong|wrong|check (it )?yourself|you missed|don'?t|stop|be careful|"
                        r"i told you|i asked)\b", re.I)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this machine's token to memory-server requests
SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth
QDRANT = os.environ.get("LESSONS_QDRANT", "http://127.0.0.1:6333")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qdrant_key  # noqa: E402
LLM_URL = os.environ.get("LESSONS_JUDGE_URL") or __import__("selector").lm_studio_url()
LLM_MODEL = os.environ.get("LESSONS_JUDGE_MODEL", "qwen/qwen3.8-27b")
KEY_FILE = os.path.join(ROOT, ".llm_key")
MIN_CONFIDENCE = 0.7
# test sessions, plus your own LESSONS_EXCLUDE_SESSIONS (session id prefixes, comma separated: e.g. a bulk import)
EXCLUDE = tuple(x for x in os.environ.get("LESSONS_EXCLUDE_SESSIONS", "").split(",") if x.strip()) + ("TST", "GUARD-", "HOOKSMOKE", "SMOKE-", "TESTSESS", "WINSESS", "PYPROBE", "LOGTEST", "WSTEST")
MACHINE = re.compile(r"^\s*<(task-notification|ci-monitor-event|scheduled-task|system-reminder|local-command|command-)")
NEEDS_QUOTE = {"followed", "contradicted", "should_have_followed"}

JUDGE = """You audit a memory system for an AI coding assistant. Just before the assistant acted, a stored MEMORY was shown to it. Using only the TRANSCRIPT, decide what happened to that memory.

Verdicts:
- followed: the assistant did what the memory says, or visibly used its information, in this exchange.
- should_have_followed: the memory applied to what was being done here, but the assistant did not follow it.
- not_needed: the memory is about the same area, but nothing in this exchange called for it.
- wrong_memory: the memory has nothing to do with what was asked or done.
- contradicted: the user or the evidence in the transcript shows the memory's claim is wrong.

Rules:
- Choose followed only if you can quote the assistant doing it.
- "evidence" is copied EXACTLY from the TRANSCRIPT or NEXT USER MESSAGE, at most 200 characters. Empty only for wrong_memory or not_needed.
- If you cannot tell, answer not_needed with low confidence.

Reply with one JSON object and nothing else:
{"verdict": "...", "evidence": "...", "confidence": 0.0, "reason": "one short sentence"}"""


JUDGE_B = """You audit a memory system for an AI coding assistant. Just before the assistant acted, a stored MEMORY was shown to it. Answer each question using only what is written below.

1. about_this_work: is the MEMORY about the same specific task, system or problem the assistant is working on in this exchange? Sharing a repository, a word, or a general area is NOT enough. true or false.
2. acted_on: did the assistant take an ACTION that follows the memory: a command it ran, a file it changed, a check it performed? What the assistant says, and any status line it sets about itself, do not count. If true, copy into action_quote the exact TOOL or RESULT line that shows the action.
3. ignored_when_it_applied: only if about_this_work is true and acted_on is false: did this exchange call for doing what the memory says, and the assistant did not? true or false.
4. shown_wrong: does the transcript or the next user message show that the memory's claim is wrong? If true, copy the exact words into wrong_quote.
5. next_is_correction: is the NEXT USER MESSAGE the user correcting or criticising what the assistant did or failed to do? A new request or a plain question is false.

Reply with one JSON object and nothing else:
{"about_this_work": false, "acted_on": false, "action_quote": "", "ignored_when_it_applied": false, "shown_wrong": false, "wrong_quote": "", "next_is_correction": false, "reason": "one short sentence"}"""


JUDGE_C = """You audit a memory system for an AI coding assistant. Just before the assistant acted, a stored MEMORY was shown to it. Answer each question using only what is written below.

1. fits_this_work: would a careful engineer doing exactly this exchange want this memory in front of them right now? TRUE when it covers the same system, command or step as the work, even in different words: pushing a deploy tag is a push; copying a secret between projects is provisioning a secret; measuring one approach against another is running an eval. FALSE when it only shares a word, the repository, or a general area with the work.
2. acted_on: did the assistant take an ACTION that follows the memory: a command it ran, a file it changed, a check it performed? What the assistant says, and any status line it sets about itself, do not count. If true, copy the exact TOOL or RESULT line into action_quote.
3. violated: independently of question 1: during this exchange, did the assistant do something the memory warns against, or skip a step the memory prescribes for what it was doing? If true, copy the exact TOOL or RESULT line of that action into violated_quote.
4. shown_wrong: does the transcript or the next user message show that the memory's claim is wrong? If true, copy the exact words into wrong_quote.
5. next_is_correction: is the NEXT USER MESSAGE the user correcting or criticising what the assistant did or failed to do? A new request or a plain question is false.

Reply with one JSON object and nothing else:
{"fits_this_work": false, "acted_on": false, "action_quote": "", "violated": false, "violated_quote": "", "shown_wrong": false, "wrong_quote": "", "next_is_correction": false, "reason": "one short sentence"}"""


def derive_c(v: dict, ex: dict) -> tuple[str, str | None]:
    """Order matters: a proven violation outranks relevance, so a "does not fit" can no longer hide a skipped step."""
    lines = [l for l in ex["transcript"].split("\n")
             if l.startswith(("TOOL ", "RESULT")) and "status_set" not in l and "Status set:" not in l]
    hay = norm(" ".join(lines))
    def found(q):
        q = norm(q or "").strip(" .\"'`")
        return len(q) >= 8 and (q in hay or q.rstrip(".…") in hay)
    wq = norm(v.get("wrong_quote") or "")
    if v.get("shown_wrong") and len(wq) >= 8 and (found(v.get("wrong_quote")) or wq in norm(ex["next"])):
        return "contradicted", None
    if v.get("violated") and found(v.get("violated_quote")):
        return "should_have_followed", None
    if v.get("acted_on") and found(v.get("action_quote")):
        return "followed", None
    if not v.get("fits_this_work"):
        return "wrong_memory", None
    return "not_needed", ("claimed an action or violation without a TOOL/RESULT quote" if v.get("acted_on") or v.get("violated") else None)


def derive_b(v: dict, ex: dict) -> tuple[str, str | None]:
    """Verdict from variant B's yes/no answers. An action counts only if its quote is found in a TOOL or RESULT line
    of the excerpt, and never in a status line the session wrote about itself."""
    lines = [l for l in ex["transcript"].split("\n")
             if l.startswith(("TOOL ", "RESULT")) and "status_set" not in l and "Status set:" not in l]
    hay = norm(" ".join(lines))
    def found(q):
        q = norm(q or "").strip(" .\"'`")
        return len(q) >= 8 and (q in hay or q.rstrip(".…") in hay)
    if v.get("shown_wrong") and found(v.get("wrong_quote")) or (v.get("shown_wrong") and norm(v.get("wrong_quote") or "") in norm(ex["next"]) and len(norm(v.get("wrong_quote") or "")) >= 8):
        return "contradicted", None
    if not v.get("about_this_work"):
        return "wrong_memory", None
    if v.get("acted_on"):
        if found(v.get("action_quote")):
            return "followed", None
        return "not_needed", "claimed an action but its quote is not a TOOL/RESULT line"
    if v.get("ignored_when_it_applied"):
        return "should_have_followed", None
    return "not_needed", None


def jl(path: str) -> list[dict]:
    out = []
    try:
        for ln in open(path, errors="replace"):
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
    except OSError:
        pass
    return out


def norm(t: str) -> str:
    return " ".join((t or "").split()).lower()


def memories() -> dict:
    body = json.dumps({"limit": 2000, "with_payload": True}).encode()
    req = urllib.request.Request(f"{QDRANT}/collections/lessons/points/scroll", data=body,
                                 headers=qdrant_key.headers({"Content-Type": "application/json"}))
    pts = json.load(urllib.request.urlopen(req, timeout=20))["result"]["points"]
    return {p["id"][:8]: p["payload"] for p in pts}


def deliveries() -> list[dict]:
    """Memories actually shown at a prompt: server injected_ids minus what the hook suppressed as already seen.
    Duplicate /prompt calls for one prompt (a known double-invocation) count once."""
    hooks = [h for h in jl(HOOKS) if h.get("hook") == "user_prompt" and h.get("decision") == "called_prompt"]
    seen, out = set(), []
    for e in jl(EVENTS):
        if e.get("event") != "http.prompt" or not e.get("injected_ids"):
            continue
        s = e.get("session") or ""
        if not s or s.startswith(EXCLUDE):
            continue
        key = (s, e.get("prompt_sha1"))
        if key in seen:
            continue
        seen.add(key)
        t = e["ts"]
        suppressed = set()
        for h in hooks:
            if (h.get("session") or "") == s and abs(_t(h["ts"]) - _t(t)) < 30:
                suppressed |= {x[:8] for x in (h.get("ids_deduped") or [])}
        for mid in e["injected_ids"]:
            if mid[:8] not in suppressed:
                out.append({"session": s, "ts": t, "id": mid[:8], "prompt": e.get("prompt_preview") or "",
                             "delivery": f"{s}|{t[:19]}"})
    return out


def transcript_deliveries(since: str, only: str | None = None) -> list[dict]:
    """Deliveries read from the transcripts themselves: every "From memory, before you act" block Claude Code attached
    to a human prompt, whatever picked it (cosine before 2026-09-10, the selector after). The logs only go back to
    2026-09-10; the transcripts go back as far as they are kept. Judge quality does not depend on who selected."""
    out, seen = [], set()
    for f in glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")):
        sid = os.path.basename(f)[:12]
        if only:
            if not sid.startswith(only):
                continue
        elif sid.startswith(EXCLUDE):
            continue
        last_human, last_ts = None, None
        for ln in open(f, errors="replace"):
            try:
                d = json.loads(ln)
            except Exception:
                continue
            ts = d.get("timestamp") or ""
            if ts < since:
                continue
            c = (d.get("message") or {}).get("content")
            t = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""
            if d.get("type") == "user" and t.strip() and not MACHINE.match(t) and "From memory, before you act" not in t \
                    and not t.startswith(("Stop hook", "[Request interrupted")):
                last_human, last_ts = t, ts
            if "From memory, before you act" in ln and last_human and ts and abs(_t(ts) - _t(last_ts)) < 60:
                i = ln.find("From memory, before you act")
                blk = ln[i:i + 6000]
                end = blk.find("## ", 30)
                blk = blk[:end] if end > 0 else blk
                for mid in dict.fromkeys(re.findall(r"- \[([0-9a-f]{8})", blk)):
                    key = (sid, last_ts[:19], mid)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({"session": sid, "ts": last_ts, "id": mid, "prompt": " ".join(last_human.split())[:300],
                                "delivery": f"{sid}|{last_ts[:19]}", "source": "transcript"})
    out.sort(key=lambda d: d["ts"])
    return out


def _t(iso: str) -> float:
    import datetime as dt
    return dt.datetime.fromisoformat(iso).timestamp()


def excerpt(session: str, ts: str, prompt: str) -> dict | None:
    files = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session}*.jsonl"))
    if not files:
        return None
    rows = jl(files[0])
    t0 = _t(ts)

    def text_of(d):
        c = (d.get("message") or {}).get("content")
        return c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""

    def human(d):
        t = text_of(d)
        return d.get("type") == "user" and t.strip() and not MACHINE.match(t) and "From memory, before you act" not in t \
            and not t.startswith(("Stop hook", "[Request interrupted"))

    start = None
    for i, d in enumerate(rows):
        if human(d) and d.get("timestamp") and abs(_t(d["timestamp"]) - t0) < 180 and norm(text_of(d))[:40] == norm(prompt)[:40]:
            start = i
            break
    if start is None:
        return None
    parts, nxt = [], ""
    for d in rows[start + 1:]:
        if human(d):
            nxt = text_of(d)[:600]
            break
        c = (d.get("message") or {}).get("content")
        if not isinstance(c, list):
            continue
        for b in c:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and d.get("type") == "assistant" and b.get("text", "").strip():
                parts.append("ASSISTANT: " + " ".join(b["text"].split())[:500])
            elif b.get("type") == "tool_use":
                inp = b.get("input") or {}
                arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("situation") or json.dumps(inp)[:150]
                parts.append(f"TOOL {b.get('name')}: " + " ".join(str(arg).split())[:220])
            elif b.get("type") == "tool_result":
                r = b.get("content")
                r = r if isinstance(r, str) else " ".join(x.get("text", "") for x in r if isinstance(x, dict)) if isinstance(r, list) else ""
                parts.append(("RESULT (error): " if b.get("is_error") else "RESULT: ") + " ".join(r.split())[:200])
    body = "\n".join(parts)
    if len(body) > 9000:
        body = body[:6000] + "\n[... middle omitted ...]\n" + body[-3000:]
    return {"prompt": text_of(rows[start])[:800], "transcript": body, "next": nxt}


def ask(memory: dict, mid: str, ex: dict, variant: str = "a") -> dict:
    key = open(KEY_FILE).read().strip() if os.path.exists(KEY_FILE) else ""
    mem = (f"MEMORY [{mid}] ({memory.get('kind')}): WHEN: {memory.get('trigger')}\nDO: {memory.get('rule')}"
           + (f"\nNOT (a claim that turned out wrong): {memory.get('wrong_prior')}" if memory.get("wrong_prior") else ""))
    user = f"{mem}\n\nUSER PROMPT: {ex['prompt']}\n\nTRANSCRIPT (what the assistant did next):\n{ex['transcript'] or '(nothing)'}\n\nNEXT USER MESSAGE: {ex['next'] or '(none yet)'}"
    body = {"model": LLM_MODEL, "temperature": 0.0, "max_tokens": 300,
            "messages": [{"role": "system", "content": {"b": JUDGE_B, "c": JUDGE_C}.get(variant, JUDGE)}, {"role": "user", "content": user}],
            "reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(LLM_URL.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})})
    t = time.time()
    d = json.load(urllib.request.urlopen(req, timeout=180))
    raw = d["choices"][0]["message"].get("content") or ""
    m = re.search(r"\{.*\}", raw, re.S)
    v = json.loads(m.group(0)) if m else {"verdict": "unparseable", "reason": raw[:200]}
    v["ms"] = round((time.time() - t) * 1000)
    return v


def selector_input(session: str, ts: str, prompt: str) -> str | None:
    """The exact user turn the selector saw for this prompt (logged since 2026-09-10 11:21Z), if any."""
    t0 = _t(ts)
    best = None
    for e in jl(EVENTS):
        if e.get("event") == "selector.call" and e.get("purpose") == "prompt" and e.get("user_msg") \
                and abs(_t(e["ts"]) - t0) < 40 and norm(e["user_msg"]).startswith("task: " + norm(prompt)[:30]):
            best = e["user_msg"]
    return best


def check(v: dict, ex: dict) -> str | None:
    """Why this verdict must not be used, or None."""
    if v.get("verdict") not in ("followed", "wrong_memory", "contradicted", "should_have_followed", "not_needed"):
        return "unknown verdict"
    try:
        if float(v.get("confidence") or 0) < MIN_CONFIDENCE:
            return "low confidence"
    except (TypeError, ValueError):
        return "no confidence"
    q = norm(v.get("evidence") or "").strip(" .\"'")
    if v["verdict"] in NEEDS_QUOTE:
        if len(q) < 8:
            return "no quote"
        hay = norm(ex["transcript"] + " " + ex["next"] + " " + ex["prompt"])
        if q not in hay and q.rstrip(".…") not in hay:
            return "quote not in transcript"
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="main flow: send feedback to the server (not used yet)")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--all", action="store_true", help="re-judge deliveries already judged")
    ap.add_argument("--resume", action="store_true", help="fork: keep this fork's results and judge only what is not in them yet")
    ap.add_argument("--source", default="logs", choices=["logs", "transcripts"])
    ap.add_argument("--only-session", help="judge just this session, even one normally excluded (e.g. the session building this)")
    ap.add_argument("--since", default="2026-09-08")
    ap.add_argument("--sheet", help="write a blind labelling sheet for these deliveries to this path and exit")
    ap.add_argument("--cases", help="label file for --validate (default eval/judge_cases.json)")
    ap.add_argument("--variant", default="a", choices=["a", "b", "c"], help="b: yes/no, action-only evidence, model-judged corrections; c: b with a calibrated fit question and violations checked independently")
    a = ap.parse_args()
    mems = memories()
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    todo = transcript_deliveries(a.since, a.only_session) if a.source == "transcripts" else deliveries()
    todo = [d for d in todo if (mems.get(d["id"]) or {}).get("kind") != "note"]   # prompt-time delivery no longer sends notes
    if a.sheet:
        rows = []
        for i, d in enumerate(todo):
            m = mems.get(d["id"])
            ex = excerpt(d["session"], d["ts"], d["prompt"])
            if not m or not ex:
                continue
            rows.append({"n": len(rows) + 1, "session": d["session"][:8], "id": d["id"], "ts": d["ts"][:19], "prompt": d["prompt"][:220],
                         "memory": f"({m.get('kind')}, {m.get('scope')}) WHEN: {(m.get('trigger') or '')[:160]} | DO: {(m.get('rule') or '')[:160]}",
                         "next_user": ex["next"][:220],
                         "relevant": None, "correction": None})
        json.dump({"_comment": "Blind labels: fill relevant (true/false) and correction (true/false) BEFORE looking at any judge output.",
                   "cases": rows}, open(a.sheet, "w"), indent=1)
        print(f"sheet: {len(rows)} deliveries -> {a.sheet}")
        return 0
    lab_of = None
    if a.validate:
        label_file = a.cases or os.path.join(ROOT, "eval", "judge_cases.json")
        if not os.path.exists(label_file):
            print(f"no label file {label_file}: label your own deliveries, format in eval/judge_cases.example.json")
            return 2
        cases = json.load(open(label_file))["cases"]
        lab_of = lambda d: next((c for c in cases if c["session"] == d["session"][:8] and c["id"] == d["id"]  # noqa: E731
                                 and norm(d["prompt"]).startswith(norm(c["prompt"])[:25])), None)
        todo = [d for d in todo if lab_of(d)]
    elif a.apply and not a.all:
        todo = [d for d in todo if f"{d['delivery']}|{d['id']}" not in state]
    fork = not a.apply and not a.validate
    global FORK
    if a.variant in ("b", "c"):
        FORK = FORK + "-" + a.variant
    if a.only_session:
        FORK = FORK + "-" + a.only_session[:8]
    by_prompt: dict = {}
    if fork:
        os.makedirs(FORK, exist_ok=True)
        done = []
        if a.resume and os.path.exists(os.path.join(FORK, "results.jsonl")):
            done = [json.loads(l) for l in open(os.path.join(FORK, "results.jsonl")) if l.strip()]
        # gap_candidates and proposed cases are rebuilt at the end from every result, old and new; the per-verdict
        # files only ever get appended to, so on resume they already hold the earlier deliveries
        for f in ("gap_candidates.jsonl",) + (() if done else ("results.jsonl", "would_apply.jsonl", "review_queue.jsonl", "session_behaviour.jsonl")):
            open(os.path.join(FORK, f), "w").close()
        proposed = []
        if done:
            pf = os.path.join(FORK, "proposed_eval_cases.json")
            proposed = json.load(open(pf)).get("cases", []) if os.path.exists(pf) else []
            seen = {f"{r['delivery']}|{r['id']}" for r in done}
            before = len(todo)
            todo = [d for d in todo if f"{d['delivery']}|{d['id']}" not in seen]
            print(f"resume: {len(done)} already judged in this fork, {before - len(todo)} of them in this set")
            for r in done:
                key = (r["session"], r["prompt"][:60])
                g = by_prompt.setdefault(key, {"prompt": r["prompt"], "session": r["session"], "ts": r["ts"], "next": r.get("next_user") or "", "verdicts": []})
                g["verdicts"].append((r["id"], r.get("verdict"), r.get("unused_because")))
                if a.variant in ("b", "c"):
                    g["correction"] = g.get("correction") or bool(r.get("next_is_correction"))
    print(f"{len(todo)} deliveries to judge ({'APPLY to main flow' if a.apply else 'validate' if a.validate else 'fork: ' + FORK})\n")
    agree = n_lab = 0
    for d in todo:
        m = mems.get(d["id"])
        ex = excerpt(d["session"], d["ts"], d["prompt"])
        if not m or not ex:
            print(f"  skip {d['id']} for {d['prompt'][:50]!r}: {'memory gone' if not m else 'transcript not found'}")
            continue
        try:
            v = ask(m, d["id"], ex, a.variant)
            if a.variant in ("b", "c"):
                v["verdict"], why_not = (derive_c if a.variant == "c" else derive_b)(v, ex)
                v["confidence"] = 1.0
                if why_not:
                    v["reason"] = f"{v.get('reason')} [{why_not}]"
                v["evidence"] = v.get("violated_quote") or v.get("action_quote") or v.get("wrong_quote") or ""
        except Exception as e:
            print(f"  judge failed on {d['id']}: {type(e).__name__}: {e}")
            continue
        bad = check(v, ex)
        verdict = v.get("verdict")
        line = f"{d['session'][:8]} {d['id']} {verdict:21} {float(v.get('confidence') or 0):.2f} {v.get('ms')}ms | {d['prompt'][:52]!r}"
        if bad:
            line += f"  [not used: {bad}]"
        print(line)
        if v.get("evidence"):
            print(f"{'':24}evidence: {str(v['evidence'])[:140]!r}")
        print(f"{'':24}reason:   {str(v.get('reason'))[:160]}")
        if a.validate:
            lab = lab_of(d)
            ok = (verdict == "wrong_memory") == (lab["expect"] == "irrelevant")
            agree += ok
            n_lab += 1
            print(f"{'':24}hand label: {lab['expect']:10} -> {'AGREE' if ok else 'DISAGREE'}")
        rec = {**d, **v, "unused_because": bad, "judged_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "next_user": ex["next"][:300], "memory_trigger": (m.get("trigger") or "")[:160]}
        key = (d["session"], d["prompt"][:60])
        by_prompt.setdefault(key, {"prompt": d["prompt"], "session": d["session"], "ts": d["ts"], "next": ex["next"], "verdicts": []})
        by_prompt[key]["verdicts"].append((d["id"], verdict, bad))
        if a.variant in ("b", "c"):
            by_prompt[key]["correction"] = by_prompt[key].get("correction") or bool(v.get("next_is_correction"))
        if fork:
            def put(name, obj):
                with open(os.path.join(FORK, name), "a") as fh:
                    fh.write(json.dumps(obj) + "\n")
            put("results.jsonl", rec)
            if not bad and verdict == "followed":
                put("would_apply.jsonl", {"id": d["id"], "outcome": "helped (weak)", "evidence": v.get("evidence"), "session": d["session"]})
            if not bad and verdict == "contradicted":
                put("review_queue.jsonl", {"id": d["id"], "why": v.get("reason"), "evidence": v.get("evidence"), "session": d["session"]})
            if not bad and verdict == "should_have_followed":
                put("session_behaviour.jsonl", {"id": d["id"], "session": d["session"], "prompt": d["prompt"], "why": v.get("reason")})
            if not bad and verdict == "wrong_memory":
                um = selector_input(d["session"], d["ts"], d["prompt"])
                if um:
                    task = um.split("\n\nCONTEXT")[0].replace("TASK: ", "", 1)
                    ctx = um.split("CONTEXT (only to resolve what the TASK refers to):\n", 1)[1] if "CONTEXT (only" in um else None
                    proposed.append({"id": f"JUDGE-{d['session'][:8]}-{d['id']}", "task": task, **({"context": ctx} if ctx else {}),
                                     "must": [], "allow": [], "must_not": [d["id"]],
                                     "_note": f"judge: wrong_memory ({v.get('reason')}); live {d['ts'][:19]}Z, session {d['session'][:8]}. Add 'must' by hand if a right memory exists."})
        if a.apply and not a.validate and not bad and verdict in ("followed", "contradicted"):   # wrong_memory is a selector error: never penalise the memory
            r = urllib.request.Request(SERVER + "/feedback/judge", data=json.dumps(
                {"id": d["id"], "verdict": verdict, "delivery": d["delivery"], "session": d["session"],
                 "evidence": v.get("evidence") or v.get("reason") or ""}).encode(), headers={"Content-Type": "application/json"})
            print(f"{'':24}sent: {urllib.request.urlopen(r, timeout=15).read().decode()[:80]}")
        if not a.validate:
            state[f"{d['delivery']}|{d['id']}"] = verdict
    if a.apply:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        json.dump(state, open(STATE, "w"))
    if fork:
        # gaps: the user corrected the session right after, and nothing delivered for that prompt was followed
        gaps = 0
        for g in by_prompt.values():
            corrected = g.get("correction") if a.variant in ("b", "c") else bool(CORRECTION.search(g["next"] or ""))
            if g["next"] and corrected and not any(vd == "followed" and not b for _, vd, b in g["verdicts"]):
                gaps += 1
                with open(os.path.join(FORK, "gap_candidates.jsonl"), "a") as fh:
                    fh.write(json.dumps({"session": g["session"], "ts": g["ts"], "prompt": g["prompt"],
                                         "correction": g["next"][:300], "delivered": g["verdicts"]}) + "\n")
        json.dump({"_comment": "Proposed selector eval cases from judged wrong deliveries. Review, add a 'must' where a right memory exists, then merge into eval/cases.json by hand.",
                   "cases": proposed}, open(os.path.join(FORK, "proposed_eval_cases.json"), "w"), indent=1)
        counts = {f: sum(1 for _ in open(os.path.join(FORK, f))) for f in ("would_apply.jsonl", "review_queue.jsonl", "session_behaviour.jsonl", "gap_candidates.jsonl")}
        print(f"\nfork written to {FORK}: {len(proposed)} proposed eval cases, " + ", ".join(f"{k.split('.')[0]} {n}" for k, n in counts.items()))
    if n_lab:
        print(f"\nagreement with hand labels on relevant vs irrelevant: {agree}/{n_lab}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
