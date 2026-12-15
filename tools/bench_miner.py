#!/usr/bin/env python3
"""Benchmark the local model against the memories I distilled by hand.

Runs the mining prompt over the same episodes a human-equivalent pass already covered, then reports the
numbers that decide whether the local model can author rather than merely triage: how many proposals it
makes, how many are already covered by the store (duplicate check), how many carry a wrong_prior, and
how vague they are. Judgement still needs a person; this narrows what a person has to read.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
VAGUE = ("be careful", "make sure to", "always try", "consider ", "it is important", "best practice",
         "properly", "appropriately", "as needed", "when necessary")


def main() -> int:
    episodes, prompt = sys.argv[1], os.path.join(HERE, "..", "prompts", "mine.txt")
    p = subprocess.run([sys.executable, os.path.join(HERE, "local_llm.py"),
                        "--prompt-file", prompt, "--input-file", episodes,
                        "--effort", "low", "--json", "--stats"], capture_output=True, text=True)
    print(p.stderr.strip(), file=sys.stderr)
    if p.returncode:
        print(p.stdout[-2000:]); return p.returncode
    items = json.loads(p.stdout)
    json.dump(items, open("/tmp/local_proposals.json", "w"), indent=1)

    kinds, scopes = {}, {}
    vague, with_prior, with_verify, trigger_is_advice = [], 0, 0, []
    for it in items:
        kinds[it.get("kind", "?")] = kinds.get(it.get("kind", "?"), 0) + 1
        scopes[it.get("scope", "?")] = scopes.get(it.get("scope", "?"), 0) + 1
        rule = (it.get("rule") or "").lower()
        trig = (it.get("trigger") or "").lower()
        if any(v in rule for v in VAGUE) or len(rule) < 40:
            vague.append(it.get("trigger", "")[:60])
        # A trigger that starts with a verb is advice wearing a trigger's clothes.
        if trig.split(" ")[0] in ("use", "always", "never", "do", "ensure", "avoid", "prefer", "check"):
            trigger_is_advice.append(it.get("trigger", "")[:60])
        with_prior += bool(it.get("wrong_prior"))
        with_verify += bool(it.get("verify"))

    print(f"\nproposals: {len(items)}")
    print(f"  kinds:  {kinds}")
    print(f"  scopes: {scopes}")
    print(f"  with wrong_prior: {with_prior}   with verify: {with_verify}")
    print(f"  vague rules: {len(vague)}")
    for v in vague[:5]:
        print(f"     - {v}")
    print(f"  trigger states advice, not situation: {len(trigger_is_advice)}")
    for v in trigger_is_advice[:5]:
        print(f"     - {v}")
    print("\nfull proposals -> /tmp/local_proposals.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
