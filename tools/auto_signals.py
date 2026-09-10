#!/usr/bin/env python3
"""Automatic memory signals: what sessions did with the memories they were given, without asking them.

Sessions' own lesson_feedback is the strong signal (and the Stop-hook gate now asks for it); this fills in the
deliveries nobody reported on, at a lower weight, and only in ways that cannot hurt a good memory:

  judge (variant C) followed      -> POST /feedback/judge: +0.075 confidence (half a session's "helped")
  judge wrong_memory              -> counted as judge_misfit, and a selector test case for review. The memory is
                                     not penalised: on 59 labelled deliveries 4 of 24 such verdicts were false,
                                     and a good memory sent to the wrong task is still good
  judge contradicted              -> flagged needs_review for a person; the judge cannot tell whether a memory is true
  judge should_have_followed      -> review queue: the memory applied and the session ignored it
  session ran the memory's CHECK  -> counted as judge_checked
  corrections miner               -> review queue: "ignored" (a memory in front of the session covered the mistake)
                                     and "gap" (nothing did, so a memory may be missing)

Rules that keep it from doing harm:
  - Runs only when no real session has been active for --idle minutes and the LAN model is loaded: load on the
    box changes what the live selector picks (finding 1ec6401b), so the judge never competes with a session.
  - A delivery the session reported on itself is skipped: its own word wins.
  - Only deliveries at least an hour old, from sessions no longer active, so the "what happened next" is complete.
  - Each (delivery, memory) is judged once (state/judged.json, shared with judge_feedback.py).

    python3 tools/auto_signals.py                 # idle-gated run over everything since the last run
    python3 tools/auto_signals.py --dry-run       # judge and print, post nothing, write no state
    python3 tools/auto_signals.py --force         # skip the idle gate (live prompts will slow down)
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import judge_feedback as J  # noqa: E402

RUN_STATE = os.path.join(ROOT, "state", "auto-signals.json")
REVIEW = os.path.join(ROOT, "state", "review")
TEST = tuple(x for x in J.EXCLUDE if x.upper() == x and not x[:1].isdigit())   # test ids only, not real sessions


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def active_sessions(minutes: float) -> list[str]:
    """Real sessions with any hook activity (a prompt, a tool call, a stop) in the last `minutes`."""
    cut = time.time() - minutes * 60
    out = set()
    try:
        with open(J.HOOKS, "rb") as fh:
            fh.seek(max(0, os.path.getsize(J.HOOKS) - 3_000_000))
            lines = fh.read().decode("utf-8", "ignore").splitlines()[1:]
    except OSError:
        return []
    for l in lines:
        try:
            e = json.loads(l)
            if J._t(e["ts"]) >= cut and e.get("session") and not str(e["session"]).upper().startswith(TEST):
                out.add(e["session"][:8])
        except Exception:  # noqa: BLE001
            continue
    return sorted(out)


def model_loaded() -> bool:
    try:
        key = open(J.KEY_FILE).read().strip()
        req = urllib.request.Request(J.LLM_URL.replace("/v1", "/api/v0/models"), headers={"Authorization": f"Bearer {key}"})
        return any(m.get("state") == "loaded" for m in json.load(urllib.request.urlopen(req, timeout=5)).get("data", []))
    except Exception:  # noqa: BLE001
        return False


def self_reported(session: str) -> set[str]:
    """8-char ids this session reported on itself with lesson_feedback."""
    out = set()
    for f in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session}*.jsonl")):
        for l in open(f, errors="ignore"):
            if "lesson_feedback" not in l:
                continue
            try:
                d = json.loads(l)
            except Exception:  # noqa: BLE001
                continue
            for b in (d.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and str(b.get("name", "")).endswith("lesson_feedback"):
                    out.add(str((b.get("input") or {}).get("id") or "")[:8])
    return out


def ran_check(memory: dict, transcript: str) -> bool:
    """The memory's CHECK command, or its first step, appears in a Bash command the session ran afterwards."""
    chk = " ".join(str(memory.get("verify") or "").split())
    first = chk.split("&&")[0].split("|")[0].split(";")[0].strip().strip("`")
    if len(first) < 12:                   # too short to match without false hits ("ls", "git status")
        return False
    return any(first in line for line in transcript.splitlines() if line.startswith("TOOL Bash:"))


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(J.SERVER + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=15).read().decode())


def append(name: str, rec: dict) -> None:
    os.makedirs(REVIEW, exist_ok=True)
    with open(os.path.join(REVIEW, name), "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="ISO time; default: the last run, or 2 days ago")
    ap.add_argument("--idle", type=float, default=20.0, help="minutes without any real session activity required")
    ap.add_argument("--max", type=int, default=80, help="deliveries to judge per run")
    ap.add_argument("--no-miner", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="skip the idle gate")
    a = ap.parse_args()

    run_state = json.load(open(RUN_STATE)) if os.path.exists(RUN_STATE) else {}
    since = a.since or run_state.get("last_until") or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).isoformat(timespec="seconds")
    busy = active_sessions(a.idle)
    if not a.force and busy:
        print(f"skipped: sessions active in the last {a.idle:.0f} min: {', '.join(busy)}")
        return 0
    if not model_loaded():
        print(f"skipped: no model loaded at {J.LLM_URL}")
        return 0

    until = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat(timespec="seconds")
    recent = set(active_sessions(60))
    mems = J.memories()
    judged = json.load(open(J.STATE)) if os.path.exists(J.STATE) else {}
    todo = [d for d in J.transcript_deliveries(since[:19]) if d["ts"] < until and d["session"][:8] not in recent
            and not d["session"].upper().startswith(TEST) and (mems.get(d["id"]) or {}).get("kind") != "note"
            and f"{d['delivery']}|{d['id']}" not in judged]
    reported: dict[str, set] = {}
    counts = {"judged": 0, "self_reported": 0, "posted": 0, "checked": 0, "selector_cases": 0, "ignored_by_session": 0,
              "failed": 0}
    print(f"{len(todo)} deliveries from {since[:16]} to {until[:16]} (judging at most {a.max})\n")
    for d in todo[: a.max]:
        s8 = d["session"][:8]
        if s8 not in reported:
            reported[s8] = self_reported(d["session"])
        if d["id"] in reported[s8]:
            counts["self_reported"] += 1
            judged[f"{d['delivery']}|{d['id']}"] = "self_reported"
            continue
        m, ex = mems.get(d["id"]), J.excerpt(d["session"], d["ts"], d["prompt"])
        if not m or not ex:
            continue
        try:
            v = J.ask(m, d["id"], ex, "c")
            v["verdict"], why_not = J.derive_c(v, ex)
            v["evidence"] = v.get("violated_quote") or v.get("action_quote") or v.get("wrong_quote") or ""
        except Exception as e:  # noqa: BLE001
            counts["failed"] += 1
            print(f"  judge failed on {d['id']}: {type(e).__name__}: {e}")
            continue
        bad = J.check(v, ex)
        verdict = v["verdict"] if not bad else "unusable"
        counts["judged"] += 1
        checked = ran_check(m, ex["transcript"])
        print(f"{s8} {d['id']} {verdict:21}{' CHECK-ran' if checked else ''} | {d['prompt'][:60]!r}")
        if a.dry_run:
            continue
        sends = ([verdict] if verdict in ("followed", "wrong_memory", "contradicted") else []) + (["checked"] if checked else [])
        for vd in sends:
            try:
                post("/feedback/judge", {"id": d["id"], "verdict": vd, "delivery": d["delivery"] + ("|chk" if vd == "checked" else ""),
                                         "session": d["session"], "evidence": v.get("evidence") or v.get("reason") or ""})
                counts["posted"] += 1
                counts["checked"] += vd == "checked"
            except Exception as e:  # noqa: BLE001
                print(f"  post failed for {d['id']}: {type(e).__name__}: {e}")
        if verdict == "wrong_memory":
            um = J.selector_input(d["session"], d["ts"], d["prompt"])
            append("selector_cases.jsonl", {"session": s8, "ts": d["ts"][:19], "id": d["id"], "prompt": d["prompt"][:300],
                                            "selector_input": um, "reason": v.get("reason")})
            counts["selector_cases"] += 1
        if verdict == "should_have_followed":
            append("ignored.jsonl", {"source": "judge", "session": s8, "ts": d["ts"][:19], "id": d["id"],
                                     "prompt": d["prompt"][:300], "reason": v.get("reason")})
            counts["ignored_by_session"] += 1
        judged[f"{d['delivery']}|{d['id']}"] = verdict

    miner = {"sessions": 0, "ignored": 0, "gap": 0}
    if not a.no_miner and not a.dry_run:
        sessions = sorted({d["session"][:8] for d in J.transcript_deliveries(since[:19]) if d["ts"] < until
                           and d["session"][:8] not in recent and not d["session"].upper().startswith(TEST)})
        for s8 in sessions:
            p = subprocess.run([sys.executable, os.path.join(HERE, "mine_corrections.py"), "--session", s8, "--since", since[:19],
                                "--limit", "30"], capture_output=True, text=True, timeout=1800)
            res = os.path.join(ROOT, "state", f"corrections-{s8}", "results.jsonl")
            miner["sessions"] += 1
            if p.returncode != 0 or not os.path.exists(res):
                continue
            for r in J.jl(res):
                if r.get("category") in ("ignored", "gap"):
                    append("gaps.jsonl" if r["category"] == "gap" else "ignored.jsonl", {"source": "miner", "session": s8, **r})
                    miner[r["category"]] += 1

    if not a.dry_run:
        os.makedirs(os.path.dirname(J.STATE), exist_ok=True)
        json.dump(judged, open(J.STATE, "w"))
        json.dump({"last_run": now_iso(), "last_until": until, "since": since, **counts, "miner": miner},
                  open(RUN_STATE, "w"), indent=1)
    print(f"\n{counts}\nminer: {miner}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
