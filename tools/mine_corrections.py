#!/usr/bin/env python3
"""Find what a session missed: every time Artem corrected it, was there a memory that would have prevented it?

For each human message that corrects the session (keyword prefilter, then the LAN model confirms), take the assistant
turn it corrects and ask the model which memory, among those that EXISTED AT THAT MOMENT (created before the correction;
later ones would be hindsight), would have prevented it. Then classify:
  ignored   the memory was in the session's context (its scope's startup block, or delivered that turn) and not followed
  missed    it existed but nothing put it in front of the session: a selection or recall miss
  gap       no memory covered it: propose one
Writes state/corrections-<session>/ only; touches nothing else.

    python3 mine_corrections.py --session b02ebcb3 [--since 2026-09-08] [--limit 40]
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import judge_feedback as J  # noqa: E402  (transcript and model helpers)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
from scopes import org_for, repo_for  # noqa: E402
ROOT = J.ROOT
PREFILTER = re.compile(r"\b(you (didn'?t|did not|missed|forgot|should|need to|haven'?t)|why (did|didn'?t|is|are|you|do)|wrong|not what|"
                       r"are you sure|stop|how did you|bs\b|check (it )?yourself|i told|i asked|always|never|don'?t|wait|instead|"
                       r"not (right|correct|true)|doesn'?t (work|make sense)|again|actually|but )", re.I)
CONFIRM = """Is the USER MESSAGE correcting or criticising something the ASSISTANT just did, said or failed to do? A new request, a plain question, or a follow-up that builds on the assistant's work is NOT a correction.
Reply with JSON only: {"correction": true|false, "what_was_wrong": "short phrase naming the assistant's mistake, or empty"}"""
PREVENT = """An AI coding assistant made a mistake and the user corrected it. Below is an index of memories that existed at that moment.
Which memories, if the assistant had followed them, would have prevented the mistake? Only memories that directly address this kind of mistake qualify, not ones that share a topic. Pick at most 3, best first, or NONE.
Answer with ids only, comma separated, nothing else.

MEMORIES:
{index}"""


def llm(system: str, user: str, max_tokens: int = 120) -> str:
    key = open(J.KEY_FILE).read().strip() if os.path.exists(J.KEY_FILE) else ""
    body = {"model": J.LLM_MODEL, "temperature": 0.0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(J.LLM_URL.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})})
    return (json.load(urllib.request.urlopen(req, timeout=300))["choices"][0]["message"].get("content") or "").strip()


def turns(path: str, since: str) -> list[dict]:
    """[{ts, human, prev_assistant, injected_ids}] for each human message."""
    out, prev, injected = [], "", []
    for ln in open(path, errors="replace"):
        try:
            d = json.loads(ln)
        except Exception:
            continue
        ts = d.get("timestamp") or ""
        c = (d.get("message") or {}).get("content")
        t = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else ""
        if "From memory, before you act" in ln:
            injected += re.findall(r"- \[([0-9a-f]{8})", ln[ln.find("From memory"):][:6000])
        if d.get("type") == "assistant" and t.strip():
            prev = t
        if d.get("type") == "user" and t.strip() and not J.MACHINE.match(t) and "From memory, before you act" not in t \
                and not t.startswith(("Stop hook", "[Request interrupted", "This session is being continued")):
            if ts >= since:
                out.append({"ts": ts, "human": " ".join(t.split())[:600], "prev": " ".join(prev.split())[-1500:],
                            "injected": sorted(set(injected))})
            injected = []
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--since", default="2026-09-08")
    ap.add_argument("--limit", type=int, default=60)
    a = ap.parse_args()
    files = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{a.session}*.jsonl"))
    if not files:
        print("no transcript")
        return 1
    mems = {}
    body = json.dumps({"limit": 3000, "with_payload": True}).encode()
    for p in json.load(urllib.request.urlopen(urllib.request.Request(f"{J.QDRANT}/collections/lessons/points/scroll", data=body,
                                                                    headers={"Content-Type": "application/json"}), timeout=30))["result"]["points"]:
        if p["payload"].get("kind") != "note":
            mems[p["id"][:8]] = p["payload"]
    cands = [t for t in turns(files[0], a.since) if PREFILTER.search(t["human"])][: a.limit]
    start_cwd = next((json.loads(l).get("cwd") for l in open(files[0], errors="ignore") if '"cwd"' in l), None) or ROOT
    out_dir = os.path.join(ROOT, "state", f"corrections-{a.session[:8]}")
    os.makedirs(out_dir, exist_ok=True)
    res_path = os.path.join(out_dir, "results.jsonl")
    open(res_path, "w").close()
    print(f"{len(cands)} candidate messages after the keyword prefilter\n")
    tally = {"ignored": 0, "missed": 0, "gap": 0, "not a correction": 0}
    for t in cands:
        try:
            cj = json.loads(re.search(r"\{.*\}", llm(CONFIRM, f"ASSISTANT: {t['prev']}\n\nUSER MESSAGE: {t['human']}"), re.S).group(0))
        except Exception:
            continue
        if not cj.get("correction"):
            tally["not a correction"] += 1
            continue
        # memories that existed then; their text as it read then is not kept, so current text stands in
        existed = {i: m for i, m in mems.items() if (m.get("created_at") or "9") < t["ts"]}
        index = "\n".join(f"[{i}] ({m.get('kind')}, {m.get('scope')}) WHEN: {(m.get('trigger') or '')[:110]} | DO: {(m.get('rule') or '')[:140]}"
                          for i, m in sorted(existed.items()))
        ans = llm(PREVENT.replace("{index}", index),
                  f"WHAT THE ASSISTANT DID:\n{t['prev']}\n\nTHE USER'S CORRECTION: {t['human']}\n\nTHE MISTAKE: {cj.get('what_was_wrong')}", 48)
        picks = [] if re.search(r"\bNONE\b", ans) and not re.search(r"[0-9a-f]{8}", ans) else \
            [x for x in dict.fromkeys(re.findall(r"\b[0-9a-f]{8}\b", ans)) if x in existed][:3]
        # in context = delivered that turn, or loaded at start in the scope of the folder the session started in
        startup_scopes = {"global", repo_for(start_cwd), org_for(start_cwd)}
        def where(i):
            m = existed[i]
            if i in t["injected"]:
                return "delivered this turn"
            if m.get("scope") in startup_scopes and m.get("kind") in ("preference", "lesson", "fact"):
                return "in the startup block"
            return "not in front of the session"
        if not picks:
            cat = "gap"
        elif any(where(i) != "not in front of the session" for i in picks):
            cat = "ignored"
        else:
            cat = "missed"
        tally[cat] += 1
        rec = {"ts": t["ts"][:19], "correction": t["human"][:300], "mistake": cj.get("what_was_wrong"), "category": cat,
               "memories": [{"id": i, "where": where(i), "trigger": (existed[i].get("trigger") or "")[:120]} for i in picks]}
        with open(res_path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        print(f"{t['ts'][5:16]} {cat:8} | {cj.get('what_was_wrong', '')[:70]}")
        print(f"{'':20}you: {t['human'][:110]!r}")
        for m in rec["memories"]:
            print(f"{'':20}-> {m['id']} [{m['where']}] {m['trigger'][:80]}")
    print(f"\n{tally}\nwritten: {res_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
