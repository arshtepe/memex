#!/usr/bin/env python3
"""Daily health review of the lessons memory store.

Two halves. The metrics half is arithmetic over Qdrant and yesterday's transcripts and always runs.
The judgement half asks the local LLM (LM Studio) what the numbers mean and what to change; if no
model is loaded the report still stands on its numbers alone and says so.

Written because the failures found by hand on 2026-09-09 were all invisible from inside a session:
two thirds of prompt-time injections firing on machine turns, the same note injected 21 times, and a
Stop hook blocking reports that already stated their verification.

    python3 daily_review.py [--date YYYY-MM-DD] [--no-llm] [--stdout]
"""
from __future__ import annotations

import argparse
import ast
import collections
import datetime as dt
import glob
import json
import math
import os
import re
import sys
import urllib.request

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QDRANT = os.environ.get("LESSONS_QDRANT", "http://127.0.0.1:6333")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qdrant_key  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this machine's token to memory-server requests
SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth
PROJECTS = os.path.join(HOME, ".claude", "projects")
REPORTS = os.path.join(ROOT, "reports")


def _review_scopes() -> list:
    """Scopes whose session-start block size the report tracks: scopes.json "review_scopes", global by default."""
    try:
        with open(os.environ.get("LESSONS_SCOPES_CONFIG") or next((p for p in (os.path.join(ROOT, "config", "scopes.json"), os.path.join(ROOT, "config", "scopes.example.json")) if os.path.exists(p)), "")) as fh:
            return list(json.load(fh).get("review_scopes") or ["global"])
    except (OSError, ValueError):
        return ["global"]


REVIEW_SCOPES = _review_scopes()

DUP_REVIEW = 0.78          # below the write-time gate of 0.85: these are the ones that slipped through
NEVER_RECALLED_WARN = 60   # days
IN_FLIGHT = re.compile(r"fixed on branch|fixed in commit|commit [0-9a-f]{8,}|branch `?fix/|until \d{4}-\d{2}-\d{2}", re.I)
MERGED = re.compile(r"\bmerged\b", re.I)


def describes_fix_in_flight(body: str) -> bool:
    """A finding naming an unmerged fix. One that says the fix merged is past tense already: one was listed on
    2026-09-12 only because it cites the merge commit of its PR."""
    return bool(IN_FLIGHT.search(body)) and not MERGED.search(body)


MACHINE_TURN = re.compile(r"^\s*<(task-notification|ci-monitor-event|system-reminder|local-command|command-name)", re.I)


# ---- small helpers -----------------------------------------------------------
def http_json(url: str, body: dict | None = None, timeout: float = 20.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={**({"Content-Type": "application/json"} if data else {}),
                                          **(qdrant_key.headers() if url.startswith(QDRANT) else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def days_since(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        d = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return (dt.datetime.now(dt.timezone.utc) - d).days


# ---- store health ------------------------------------------------------------
def load_points() -> list[dict]:
    out, cursor = [], None
    while True:
        body = {"limit": 500, "with_payload": True, "with_vector": True}
        if cursor:
            body["offset"] = cursor
        res = http_json(f"{QDRANT}/collections/lessons/points/scroll", body)["result"]
        out.extend(res["points"])
        cursor = res.get("next_page_offset")
        if not cursor:
            break
    return out


def store_health(points: list[dict]) -> dict:
    act = [p for p in points if p["payload"].get("status") == "active"]
    by_kind = collections.Counter(p["payload"].get("kind") for p in act)
    recalls = sum(int(p["payload"].get("times_recalled") or 0) for p in act)
    helped = sum(int(p["payload"].get("times_helped") or 0) for p in act)
    contra = sum(int(p["payload"].get("times_contradicted") or 0) for p in act)

    # findings that assert a defect with a fix already in flight: these go wrong silently when it lands
    in_flight = []
    for p in act:
        pl = p["payload"]
        if pl.get("kind") != "finding":
            continue
        body = (pl.get("rule") or "") + " " + (pl.get("evidence") or "")
        if describes_fix_in_flight(body):
            in_flight.append({"id": p["id"][:8], "age": days_since(pl.get("created_at")),
                              "verify": bool(pl.get("verify")),
                              "what": (pl.get("trigger") or "")[:90]})

    # duplicates that the 0.85 write gate let through
    dups = []
    vecs = [(p, p.get("vector")) for p in act]
    vecs = [(p, v if not isinstance(v, dict) else list(v.values())[0]) for p, v in vecs if v]
    for i in range(len(vecs)):
        for j in range(i + 1, len(vecs)):
            pi, vi = vecs[i]
            pj, vj = vecs[j]
            if pi["payload"].get("kind") == "note" or pj["payload"].get("kind") == "note":
                continue
            s = cosine(vi, vj)
            if s >= DUP_REVIEW:
                dups.append({"a": pi["id"][:8], "b": pj["id"][:8], "score": round(s, 3),
                             "ka": pi["payload"].get("kind"), "kb": pj["payload"].get("kind"),
                             "what": (pi["payload"].get("trigger") or "")[:80]})
    dups.sort(key=lambda d: -d["score"])

    stale = [{"id": p["id"][:8], "kind": p["payload"].get("kind"), "age": days_since(p["payload"].get("created_at")),
              "what": (p["payload"].get("trigger") or "")[:80]}
             for p in act
             if p["payload"].get("kind") not in ("note", "preference")
             and int(p["payload"].get("times_recalled") or 0) == 0
             and (days_since(p["payload"].get("created_at")) or 0) >= NEVER_RECALLED_WARN]

    numeric_no_verify = [{"id": p["id"][:8], "what": (p["payload"].get("trigger") or "")[:80]}
                         for p in act
                         if p["payload"].get("kind") == "finding" and not p["payload"].get("verify")
                         and re.search(r"\b\d+\s*%|\b\d+/\d+\b", p["payload"].get("rule") or "")]

    return {"active": len(act), "by_kind": dict(by_kind), "recalls": recalls, "helped": helped,
            "contradicted": contra,
            "feedback_rate": round((helped + contra) / recalls, 3) if recalls else 0.0,
            "at_default_conf": sum(1 for p in act if round(float(p["payload"].get("confidence") or .5), 2) == 0.50),
            "in_flight_findings": in_flight, "duplicate_pairs": dups[:12],
            "never_recalled": stale[:12], "numeric_without_verify": numeric_no_verify[:12]}


def block_sizes() -> dict:
    out = {}
    try:
        http_json(f"{SERVER}/health")          # only whether the server is up
    except Exception:
        return out
    for sc in REVIEW_SCOPES:
        try:
            with urllib.request.urlopen(f"{SERVER}/context?scope={sc}", timeout=20) as r:
                out[sc] = len(r.read()) // 4
        except Exception:
            pass
    return out


# ---- session behaviour -------------------------------------------------------
def evidence_patterns(path: str | None = None):
    """(claim, evidence) regexes read from the Stop hook. The claim pattern was DONE until 2026-09-11 and CLAIM since;
    that rename crashed the 09-13 run. Either may be None if the hook changes shape again."""
    src = open(path or os.path.join(ROOT, "hooks", "stop_check.py")).read()
    ns = {"re": re}
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in ("CLAIM", "DONE", "EVIDENCE"):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<x>", "exec"), ns)
    return ns.get("CLAIM") or ns.get("DONE"), ns.get("EVIDENCE")


def stop_message_kind(txt: str) -> str | None:
    """'checkin' for the stop_feedback memory check-in, 'block' for a stop_check block, None otherwise. Both arrive as
    "Stop hook feedback"; counting them together mixed 5 check-ins into the 09-10 block count."""
    if not txt.startswith("Stop hook feedback"):
        return None
    return "checkin" if "Memory check-in" in txt else "block"


def session_behaviour(day: str) -> dict:
    DONE, EVID = evidence_patterns()
    inj_by_trigger = collections.Counter()
    inj_ids = collections.Counter()
    per_session_repeat = collections.Counter()
    tools = collections.Counter()
    stop_blocks, stop_would_block, checkins = 0, 0, 0
    sessions = set()
    inj_bytes = 0

    for f in glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")):
        last_user, prev_assistant, sid = None, None, os.path.basename(f)[:8]
        try:
            lines = open(f, errors="replace").read().splitlines()
        except OSError:
            continue
        touched = False
        for ln in lines:
            if f'"{day}' not in ln:
                continue
            touched = True
            break
        if not touched:
            continue
        for ln in lines:
            try:
                d = json.loads(ln)
            except Exception:
                continue
            ts = (d.get("timestamp") or "")[:10]
            m = d.get("message")
            txt = ""
            if isinstance(m, dict):
                c = m.get("content")
                txt = c if isinstance(c, str) else " ".join(
                    b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_use" and \
                                str(b.get("name", "")).startswith("mcp__lessons__"):
                            if ts == day:
                                tools[b["name"].replace("mcp__lessons__", "")] += 1
            if d.get("type") == "assistant" and txt.strip():
                prev_assistant = txt
            if d.get("type") == "user" and txt and "From memory, before you act" not in txt:
                last_user = txt
            if ts != day:
                continue
            sessions.add(sid)
            kind = stop_message_kind(txt) if d.get("type") == "user" else None
            if kind == "checkin":
                checkins += 1
            elif kind == "block":
                stop_blocks += 1
                p = prev_assistant or ""
                if DONE and EVID and DONE.search(p) and not EVID.search(p):
                    stop_would_block += 1
            if "From memory, before you act" in ln:
                i = ln.find("From memory, before you act")
                blk = ln[i:i + 3000]
                inj_bytes += len(blk)
                u = last_user or ""
                inj_by_trigger["machine" if MACHINE_TURN.match(u) else "human"] += 1
                for mid in sorted(set(re.findall(r"- \[([0-9a-f]{8})", blk))):
                    inj_ids[mid] += 1
                    per_session_repeat[(sid, mid)] += 1

    repeats = {f"{s}:{m}": n for (s, m), n in per_session_repeat.items() if n > 1}
    return {"sessions": len(sessions), "injections": sum(inj_by_trigger.values()),
            "injections_by_trigger": dict(inj_by_trigger),
            "injection_tokens": inj_bytes // 4,
            "repeated_within_session": repeats,
            "top_injected": inj_ids.most_common(6),
            "lessons_tool_calls": dict(tools),
            "stop_blocks": stop_blocks, "stop_blocks_still_valid": stop_would_block, "stop_checkins": checkins}


# A feedback note that proposes a change. On 2026-09-10 the first check-in answers carried four such corrections
# ("its CHECK line says port 3088; this checkout's .env uses PORT=3009", "two gaps worth adding", the tagging trap
# that fired three times) and they sat unread in the evidence text, because nothing surfaced them.
SUGGESTS_EDIT = re.compile(r"\b(gaps? worth|worth (?:adding|noting)|one (?:addition|extension)|extension worth|should also say|"
                           r"traps? that (?:actually )?fired|says .{1,60}?(?:but|while|whereas|;) .{0,40}\buses\b|"
                           r"check line says|no longer (?:true|works|exists|holds)|outdated|out of date|is wrong|was wrong|"
                           r"incorrect|inaccurate|not (?:true|accurate) (?:any ?more|now)|only (?:true|works|holds) (?:in|for|when))", re.I)
NOTE_LINE = re.compile(r"^\[(helped|confirmed|contradicted|noise|not_used) (\d{4}-\d{2}-\d{2})(?:, ([^\]]+))?\] (.+)$")


def suggested_edits(points: list[dict], since: str) -> list[dict]:
    """Feedback notes since `since` that contradict a memory or propose a change to it."""
    out = []
    for p in points:
        l = p["payload"]
        if l.get("status") != "active":
            continue
        born = str(l.get("created_at") or "")[:10]
        ev = (l.get("evidence") or "").splitlines()
        # lesson_supersede appends "Superseded <id>: ..." after the old evidence, so every note above the last such
        # line belongs to an earlier version and was either applied or deliberately left out
        cut = max([i for i, x in enumerate(ev) if x.startswith("Superseded ")], default=-1)
        for line in ev[cut + 1:]:
            m = NOTE_LINE.match(line.strip())
            # a note older than this version of the memory was carried over by lesson_supersede: already handled
            if not m or m.group(2) < since or m.group(2) < born:
                continue
            outcome, day, account, note = m.groups()
            if outcome == "contradicted" or SUGGESTS_EDIT.search(note):
                out.append({"id": str(p["id"])[:8], "kind": l.get("kind"), "outcome": outcome, "day": day,
                            "account": account or "", "note": note, "when": (l.get("trigger") or "")[:90]})
    out.sort(key=lambda r: (r["outcome"] != "contradicted", r["day"]), reverse=False)
    return out


def selector_health(day: str, paths: list[str] | None = None) -> dict:
    """The prompt-time selector's calls on `day` and its last success up to the end of that day. Its outage block has
    its own header, so the injection count above cannot show an outage: the box was unreachable from 2026-09-11 16:11Z
    and the 09-12 report still read 'prompt-time injections: 1'.

    Two distinctions the 2026-09-17 report could not make. A call the selector never attempted (breaker open, box
    down) carries ok=False like a real failure, so counting `not ok` as failed read 86 failures on 09-16 when 40
    were failures and 46 were skips. And a day with no selector.call lines at all printed '0 ok, 0 failed' with no
    last error, which does not say whether nothing asked or nothing answered: `box` carries the last selector.box
    state up to the end of the day, so the report can say the box was down and since when."""
    ok, failed, skipped, last_ok, last_error = 0, 0, collections.Counter(), None, None
    outage_blocks, box = collections.Counter(), None
    for f in paths if paths is not None else glob.glob(os.path.join(ROOT, "logs", "events.jsonl*")):
        for l in open(f, errors="ignore"):
            if l[8:18] > day or ('"selector.call"' not in l and '"selector.box"' not in l
                                 and '"outage_block"' not in l):
                continue
            try:
                e = json.loads(l)
            except ValueError:
                continue
            ts = str(e.get("ts") or "")
            if e.get("event") == "selector.call":
                if e.get("ok") and ts > (last_ok or ""):
                    last_ok = ts
                if ts[:10] == day:
                    if e.get("skipped"):
                        skipped[e["skipped"]] += 1
                    elif e.get("ok"):
                        ok += 1
                    else:
                        failed, last_error = failed + 1, e.get("error")
            elif e.get("event") == "selector.box":
                if not box or ts > box["since"]:      # the last state reached by the end of `day`
                    box = {"state": e.get("state"), "reason": e.get("reason") or "", "since": ts}
            elif ts[:10] == day and e.get("outage_block"):
                outage_blocks[e["outage_block"]] += 1
    return {"calls_ok": ok, "calls_failed": failed, "calls_skipped": dict(skipped), "last_ok": last_ok,
            "last_error": last_error, "outage_blocks": dict(outage_blocks), "box": box}


def feedback_signals(day: str, points: list[dict]) -> dict:
    """Is anyone telling the store which memories were right? Session reports, the Stop-hook gate, auto signals."""
    logs = os.path.join(ROOT, "logs")
    fb, asked = [], []
    for f in glob.glob(os.path.join(logs, "events.jsonl*")):
        for l in open(f, errors="ignore"):
            if day in l[:20] and '"tool.lesson_feedback"' in l:
                e = json.loads(l)
                if not str(e.get("id") or "").startswith("fake"):
                    fb.append(e)
    for l in open(os.path.join(logs, "hooks.jsonl"), errors="ignore"):
        if day in l[:20] and '"stop_feedback"' in l:
            e = json.loads(l)
            if e.get("decision") == "asked" and not str(e.get("session") or "").upper().startswith(("TST", "HOOKSMOKE")):
                asked += e.get("asked") or []
    answered = {str(e.get("id"))[:8] for e in fb} & set(asked)
    pay = [p["payload"] for p in points if p["payload"].get("status") == "active"]
    auto = json.load(open(os.path.join(ROOT, "state", "auto-signals.json"))) if os.path.exists(os.path.join(ROOT, "state", "auto-signals.json")) else {}
    queues = {os.path.basename(f)[:-6]: sum(1 for _ in open(f)) for f in glob.glob(os.path.join(ROOT, "state", "review", "*.jsonl"))}
    return {"session_reports": len(fb), "by_outcome": dict(collections.Counter(e.get("outcome") for e in fb)),
            "with_account": sum(1 for e in fb if e.get("account")),
            "gate_asked": len(asked), "gate_answered": len(answered),
            "auto_last_run": auto.get("last_run"), "auto_counts": {k: auto.get(k) for k in ("judged", "posted", "checked", "self_reported", "selector_cases")} if auto else {},
            "store_counters": {k: sum(int(x.get(k) or 0) for x in pay) for k in ("judge_helped", "judge_misfit", "judge_checked", "times_unused")},
            "needs_review": sum(1 for x in pay if x.get("needs_review")), "review_queues": queues}


# ---- judgement ---------------------------------------------------------------
JUDGE = """You are reviewing the health of a personal memory system used by an AI coding assistant.
Below are yesterday's measurements. Do not restate the numbers back. Answer three things, briefly:

1. What single number here is the clearest sign something is wrong, and why.
2. The two changes most worth making, each with the number that justifies it.
3. Anything that looks fine now but is trending badly.

Be concrete and short. If nothing needs changing, say so plainly instead of inventing work.

MEASUREMENTS:
{data}
"""


def judge(data: dict) -> str:
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    try:
        import local_llm
    except Exception as e:
        return f"_Local model unavailable ({e}); metrics only._"
    ok, why = local_llm.available()
    if not ok:
        return f"_Local model unavailable ({why}); metrics only. Numbers above still stand._"
    try:
        res = local_llm.generate(JUDGE.format(data=json.dumps(data, indent=1)[:14000]), effort="low")
        return local_llm.strip_thinking(res.get("text", "")).strip() or "_Model returned nothing._"
    except Exception as e:
        return f"_Local model call failed ({e}); metrics only._"


# ---- report ------------------------------------------------------------------
def render(day: str, store: dict, sess: dict, blocks: dict, verdict: str, fbs: dict | None = None) -> str:
    L = [f"# Memory review for {day}", ""]
    L.append(f"Generated {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} by `tools/daily_review.py`. "
             f"Everything above the verdict is measured; the verdict is a local model reading those numbers.")
    L += ["", "## Store", "",
          f"- active records: **{store['active']}** {store['by_kind']}",
          f"- recalls: {store['recalls']} | helped: {store['helped']} | contradicted: {store['contradicted']} "
          f"| **feedback rate: {store['feedback_rate']:.0%}**",
          f"- still at default confidence: {store['at_default_conf']} of {store['active']}"]
    if blocks:
        L.append("- session-start block: " + ", ".join(f"{k} ~{v} tok" for k, v in blocks.items()))

    L += ["", "## Sessions", "",
          f"- sessions active: {sess['sessions']}",
          f"- prompt-time injections: {sess['injections']} "
          f"({sess['injections_by_trigger']}) ~{sess['injection_tokens']} tok",
          f"- lessons tool calls: {sess['lessons_tool_calls'] or 'none'}",
          f"- Stop-hook blocks: {sess['stop_blocks']} (of which the current pattern still judges "
          f"correct: {sess['stop_blocks_still_valid']}); memory check-in asks: {sess.get('stop_checkins', 0)}"]
    sel = sess.get("selector")
    if sel:
        down = not sel["calls_ok"] and (sel["calls_failed"] or sel.get("calls_skipped") or sel.get("outage_blocks"))
        line = (f"- {'**' if down else ''}selector calls: {sel['calls_ok']} ok, {sel['calls_failed']} failed"
                + (f", {sum(sel['calls_skipped'].values())} never attempted {sel['calls_skipped']}"
                   if sel.get("calls_skipped") else "")
                + f"{'**' if down else ''}; last success {sel['last_ok'] or 'never'}; outage blocks sent: "
                + f"{sel['outage_blocks'] or 'none'}")
        box = sel.get("box")
        if box and box["state"] != "up":
            # no call at all reads as "nobody asked" unless the report says the box was down and since when
            line += f"; **box {box['state']}" + (f" ({box['reason']})" if box["reason"] else "") + f" since {box['since']}**"
        if sel["last_error"]:
            line += f"; last error: {sel['last_error']}"
        L.append(line)
    if sess["repeated_within_session"]:
        L.append(f"- **same memory injected twice in one session: {len(sess['repeated_within_session'])}** "
                 f"{list(sess['repeated_within_session'].items())[:5]}")

    if fbs:
        L += ["", "## Feedback", "",
              f"- session reports: **{fbs['session_reports']}** {fbs['by_outcome']} ({fbs['with_account']} carry the account)",
              f"- Stop-hook check-in: asked about {fbs['gate_asked']} memories, answered {fbs['gate_answered']}",
              f"- auto signals, last run {fbs['auto_last_run'] or 'never'}: {fbs['auto_counts'] or '-'}",
              f"- store counters: {fbs['store_counters']} | flagged for review: {fbs['needs_review']}",
              f"- review queues: {fbs['review_queues'] or 'empty'}"]
        if fbs.get("suggested_edits"):
            L += ["", "## Feedback that asks for an edit", "",
                  "Sessions reported these while using the memory. Apply each with lesson_supersede (or record the gap "
                  "as its own memory), then it drops off this list once the note is older than two days.", ""]
            L += [f"- `{r['id']}` ({r['kind']}) **{r['outcome']}** {r['day']}{', ' + r['account'] if r['account'] else ''}: "
                  f"{r['note'][:400]}\n  WHEN: {r['when']}" for r in fbs["suggested_edits"]]

    def section(title, rows, fmt):
        if not rows:
            return
        L.extend(["", f"## {title}", ""])
        L.extend(fmt(r) for r in rows)

    section("Findings that describe a fix already in flight", store["in_flight_findings"],
            lambda r: f"- `{r['id']}` ({r['age']}d, verify={'yes' if r['verify'] else 'NO'}) {r['what']}")
    section("Duplicate pairs the write gate let through", store["duplicate_pairs"],
            lambda r: f"- {r['score']} `{r['a']}`({r['ka']}) vs `{r['b']}`({r['kb']}) — {r['what']}")
    section("Never recalled", store["never_recalled"],
            lambda r: f"- `{r['id']}` {r['kind']}, {r['age']}d — {r['what']}")
    section("Findings asserting a number with no verify command", store["numeric_without_verify"],
            lambda r: f"- `{r['id']}` {r['what']}")

    L += ["", "## What to improve", "", verdict, ""]
    return "\n".join(L)


def already_reviewed(report: str) -> bool:
    """Has a review written into this report? The scheduled review REPLACES the "## What to improve" section with its
    "## Verdict" and the sections after it, so a finished write-up has no "What to improve" left. Checking only for that
    section let a manual run on 2026-09-16 overwrite the 09-15 write-up with bare numbers."""
    if "\n## Verdict" in report:
        return True
    return "## What to improve" in report and "_Skipped (--no-llm)._" not in report.split("## What to improve", 1)[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=(dt.date.today() - dt.timedelta(days=1)).isoformat())
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--stdout", action="store_true")
    ap.add_argument("--dry", action="store_true", help="print only; write no report file")
    ap.add_argument("--force", action="store_true", help="replace a report that already has a review verdict")
    a = ap.parse_args()

    points = load_points()
    store = store_health(points)
    sess = session_behaviour(a.date)
    blocks = block_sizes()
    sess["selector"] = selector_health(a.date)
    fbs = feedback_signals(a.date, points)
    fbs["suggested_edits"] = suggested_edits(points, (dt.date.fromisoformat(a.date) - dt.timedelta(days=2)).isoformat())
    payload = {"feedback": fbs, "store": {k: v for k, v in store.items() if k != "duplicate_pairs"} |
                        {"duplicate_pairs": store["duplicate_pairs"][:6]},
               "sessions": sess, "block_tokens": blocks}
    verdict = "_Skipped (--no-llm)._" if a.no_llm else judge(payload)
    text = render(a.date, store, sess, blocks, verdict, fbs)

    os.makedirs(REPORTS, exist_ok=True)
    path = os.path.join(REPORTS, f"{a.date}.md")
    # Never overwrite a report the scheduled Claude review has already written its verdict into, and only a report
    # for yesterday becomes latest.md (what session start points at). On 2026-09-11 manual runs for a partial day
    # replaced latest.md and dropped that morning's verdict.
    old = open(path).read() if os.path.exists(path) else ""
    reviewed = already_reviewed(old)
    if a.dry or (reviewed and not a.force):
        if reviewed and not a.dry:
            print(f"(not written: {path} already carries a review verdict; --force to replace it)", file=sys.stderr)
    else:
        with open(path, "w") as fh:
            fh.write(text)
        if a.date == (dt.date.today() - dt.timedelta(days=1)).isoformat():
            with open(os.path.join(REPORTS, "latest.md"), "w") as fh:
                fh.write(text)
    if a.stdout:
        print(text)
    else:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
