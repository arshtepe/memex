#!/usr/bin/env python3
"""What in the memory store needs a judgement to fix, grouped so a session (the daily review) can work through it.

    python3 tools/memory_hygiene.py              # counts, then each list with what to decide
    python3 tools/memory_hygiene.py --json       # the raw worklist
    python3 tools/memory_hygiene.py --limit 200  # longer lists (default 60 each)

Every item is a decision for a model, not a rule to apply blindly:
  unclassified    no `ages` class: decide it with the rubric in lesson_record's docs, then lesson_classify(id, ages, breaks_when)
  when_titles     WHEN reads like a title or holds the rule: rewrite it as the situation a session is in, keeping the rule
                  (lesson_supersede with the same rule and a new trigger), or lesson_classify(id, when_ok=true) if it is fine
  long_rules      over the length limit or cut off at import: trim to what a session needs (lesson_supersede)
  odd_scopes      a scope that is not global, repo:, org: or dir:: fix the scope (lesson_supersede scope=...)
  buried_lead     rule opens with background or a very long sentence: lead with the instruction
  global_named    global memory that names one project: rescope it or confirm it holds everywhere
  recent_changes  written or changed in the last two days: read WHEN, DO and NOT together and fix any that disagree

Why (2026-09-17): a manual review found 178 memories with no class, 22 imported memories whose WHEN was a title, and
three 6k-char rules cut off mid-sentence. None was caught when written, and each was fixable by the same decision
repeated. The write path now nudges on the first two; this list catches what gets past it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hooks"))
import server_auth  # noqa: E402

WHAT = {
    "unclassified": "decide ages (durable / source-bound / snapshot / historical) -> lesson_classify(id, ages, breaks_when)",
    "when_titles": "rewrite WHEN as a situation (lesson_supersede, same rule) or accept it -> lesson_classify(id, when_ok=true)",
    "long_rules": "trim to what a session needs -> lesson_supersede",
    "odd_scopes": "fix the scope -> lesson_supersede(scope=...)",
    "buried_lead": "open the rule with its one-sentence instruction or finding, rest word for word -> lesson_supersede",
    "global_named": "global but names one project: move to its repo/org scope, or keep global if it holds everywhere",
    "recent_changes": "read WHEN, DO and NOT together; fix any that contradict -> lesson_supersede",
}


def fetch(limit: int) -> dict:
    with urllib.request.urlopen(f"{server_auth.SERVER}/lessons/hygiene?limit={limit}", timeout=60) as r:
        return json.loads(r.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=60)
    a = ap.parse_args()
    d = fetch(a.limit)
    if a.json:
        print(json.dumps(d, indent=1))
        return 0
    counts = d.pop("counts", {})
    print("memory hygiene: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    for k, items in d.items():
        if not items:
            continue
        shown = f" (showing {len(items)})" if counts.get(k, 0) > len(items) else ""
        print(f"\n## {k}: {counts.get(k, len(items))}{shown}\n   {WHAT.get(k, '')}")
        for it in items:
            extra = it.get("why") or (f"{it['chars']} chars" if it.get("chars") else "")
            print(f"  {it['id']} {it['kind']:10s} {it['scope']:18s} {it['trigger'][:90]}" + (f"\n      -> {extra}" if extra else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
