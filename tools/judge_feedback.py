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

    python3 judge_feedback.py                 # dry run: print verdicts, write nothing
    python3 judge_feedback.py --apply         # also send the feedback
    python3 judge_feedback.py --validate      # agreement with hand labels in eval/judge_cases.json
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
SERVER = os.environ.get("LESSONS_SERVER", "http://127.0.0.1:8765")
QDRANT = os.environ.get("LESSONS_QDRANT", "http://127.0.0.1:6333")
LLM_URL = os.environ.get("LESSONS_JUDGE_URL", "http://192.168.31.151:1234/v1")
LLM_MODEL = os.environ.get("LESSONS_JUDGE_MODEL", "qwen/qwen3.8-27b")
KEY_FILE = os.path.join(ROOT, ".llm_key")
MIN_CONFIDENCE = 0.7
EXCLUDE = ("b02ebcb3", "TST", "GUARD-", "HOOKSMOKE", "SMOKE-", "TESTSESS", "WINSESS", "PYPROBE", "LOGTEST", "WSTEST")
MACHINE = re.compile(r"^\s*<(task-notification|ci-monitor-event|scheduled-task|system-reminder|local-command|command-")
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
    req = urllib.request.Request(f"{QDRANT}/collections/lessons/points/scroll", data=body, headers={"Content-Type": "application/json"})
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


def ask(memory: dict, mid: str, ex: dict) -> dict:
    key = open(KEY_FILE).read().strip() if os.path.exists(KEY_FILE) else ""
    mem = (f"MEMORY [{mid}] ({memory.get('kind')}): WHEN: {memory.get('trigger')}\nDO: {memory.get('rule')}"
           + (f"\nNOT (a claim that turned out wrong): {memory.get('wrong_prior')}" if memory.get("wrong_prior") else ""))
    user = f"{mem}\n\nUSER PROMPT: {ex['prompt']}\n\nTRANSCRIPT (what the assistant did next):\n{ex['transcript'] or '(nothing)'}\n\nNEXT USER MESSAGE: {ex['next'] or '(none yet)'}"
    body = {"model": LLM_MODEL, "temperature": 0.0, "max_tokens": 300,
            "messages": [{"role": "system", "content": JUDGE}, {"role": "user", "content": user}],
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
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--all", action="store_true", help="re-judge deliveries already judged")
    a = ap.parse_args()
    mems = memories()
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    todo = deliveries()
    lab_of = None
    if a.validate:
        cases = json.load(open(os.path.join(ROOT, "eval", "judge_cases.json")))["cases"]
        lab_of = lambda d: next((c for c in cases if c["session"] == d["session"][:8] and c["id"] == d["id"]  # noqa: E731
                                 and norm(d["prompt"]).startswith(norm(c["prompt"])[:25])), None)
        todo = [d for d in todo if lab_of(d)]
    elif not a.all:
        todo = [d for d in todo if f"{d['delivery']}|{d['id']}" not in state]
    print(f"{len(todo)} deliveries to judge ({'apply' if a.apply else 'dry run'}{', validating' if a.validate else ''})\n")
    agree = n_lab = 0
    for d in todo:
        m = mems.get(d["id"])
        ex = excerpt(d["session"], d["ts"], d["prompt"])
        if not m or not ex:
            print(f"  skip {d['id']} for {d['prompt'][:50]!r}: {'memory gone' if not m else 'transcript not found'}")
            continue
        try:
            v = ask(m, d["id"], ex)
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
        rec = {**d, **v, "unused_because": bad, "judged_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        os.makedirs(os.path.dirname(RESULTS), exist_ok=True)
        with open(RESULTS, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        if a.apply and not bad and verdict in ("followed", "wrong_memory", "contradicted"):
            r = urllib.request.Request(SERVER + "/feedback/judge", data=json.dumps(
                {"id": d["id"], "verdict": verdict, "delivery": d["delivery"], "session": d["session"],
                 "evidence": v.get("evidence") or v.get("reason") or ""}).encode(), headers={"Content-Type": "application/json"})
            print(f"{'':24}sent: {urllib.request.urlopen(r, timeout=15).read().decode()[:80]}")
        if not a.validate:
            state[f"{d['delivery']}|{d['id']}"] = verdict
    if not a.validate:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        json.dump(state, open(STATE, "w"))
    if n_lab:
        print(f"\nagreement with hand labels on relevant vs irrelevant: {agree}/{n_lab}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
