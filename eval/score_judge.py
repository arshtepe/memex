#!/usr/bin/env python3
"""Score judge variants (fork results) against blind hand labels.

    python3 eval/score_judge.py [--labels eval/judge_cases_v2.json]

Reports per variant, on the labelled deliveries it judged:
  relevance accuracy      wrong_memory vs anything else, against relevant/irrelevant labels
  wrong_memory precision  of its "wrong memory" calls, how many were truly irrelevant. Most important: every false one
                          becomes a selector test case that teaches the selector to hold back a relevant memory.
  wrong_memory recall     of the truly irrelevant deliveries, how many it caught
  correction accuracy     per prompt, against "the next message corrects the session"
and lists every "followed" and "should have followed" claim with its quote, for a person to spot-check.
Borderline labels are scored separately.
"""
from __future__ import annotations

import argparse
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORKS = {"A": "state/judge-fork", "B": "state/judge-fork-b", "C": "state/judge-fork-c"}
CORRECTION = re.compile(r"\b(you should (already )?know|should know|are you sure|why (did|didn'?t) you|you (didn'?t|did not)|"
                        r"not what i|that'?s wrong|it is wrong|wrong|check (it )?yourself|you missed|don'?t|stop|be careful|"
                        r"i told you|i asked)\b", re.I)


def norm(t):
    return " ".join((t or "").split()).lower()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", default=os.path.join(ROOT, "eval", "judge_cases_v2.json"))
    a = ap.parse_args()
    if not os.path.exists(a.labels):
        print(f"no label file {a.labels}: label your own deliveries, format in eval/judge_cases.example.json")
        return 2
    labels = json.load(open(a.labels))["cases"]

    def label_of(r):
        return next((c for c in labels if c["session"] == r["session"][:8] and c["id"] == r["id"]
                     and norm(r["prompt"]).startswith(norm(c["prompt"])[:25])), None)

    for v, d in FORKS.items():
        path = os.path.join(ROOT, d, "results.jsonl")
        if not os.path.exists(path):
            print(f"== {v}: no results")
            continue
        rows = [json.loads(l) for l in open(path)]
        pairs = [(r, label_of(r)) for r in rows]
        pairs = [(r, l) for r, l in pairs if l]
        clear = [(r, l) for r, l in pairs if not l["borderline"]]
        bord = [(r, l) for r, l in pairs if l["borderline"]]

        def rel_acc(ps):
            ok = sum((r["verdict"] == "wrong_memory") == (l["expect"] == "irrelevant") for r, l in ps)
            return ok, len(ps)

        wm = [(r, l) for r, l in clear if r["verdict"] == "wrong_memory"]
        irr = [(r, l) for r, l in clear if l["expect"] == "irrelevant"]
        prec = sum(l["expect"] == "irrelevant" for _, l in wm)
        rec = sum(r["verdict"] == "wrong_memory" for r, _ in irr)
        # corrections: one per prompt
        per_prompt = {}
        for r, l in pairs:
            k = (r["session"], norm(r["prompt"])[:60])
            pred = bool(r.get("next_is_correction")) if v in ("B", "C") else bool(CORRECTION.search(r.get("next_user") or ""))
            per_prompt.setdefault(k, (pred, l["correction"]))
        cor_ok = sum(p == t for p, t in per_prompt.values())
        verdicts = {}
        for r, _ in pairs:
            verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
        ra, rn = rel_acc(clear)
        ba, bn = rel_acc(bord)
        print(f"== {v}  ({len(pairs)} labelled deliveries judged; verdicts {verdicts})")
        print(f"   relevance, clear labels:    {ra}/{rn} ({100 * ra // max(rn, 1)}%)   borderline: {ba}/{bn}")
        print(f"   wrong_memory precision:     {prec}/{len(wm)}   <- false ones would become harmful selector cases")
        print(f"   wrong_memory recall:        {rec}/{len(irr)}")
        print(f"   correction per prompt:      {cor_ok}/{len(per_prompt)}")
        bad_wm = [f"{r['id']} ({r['prompt'][:40]!r})" for r, l in wm if l["expect"] != "irrelevant"]
        if bad_wm:
            print(f"   false wrong_memory:         {bad_wm}")
        for kind in ("followed", "should_have_followed"):
            items = [(r, l) for r, l in pairs if r["verdict"] == kind]
            if items:
                print(f"   {kind} ({len(items)}), to spot-check:")
                for r, l in items:
                    print(f"      {r['id']} [{l['expect']}] {r['prompt'][:45]!r} <- {str(r.get('evidence'))[:95]!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
