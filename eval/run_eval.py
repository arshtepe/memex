#!/usr/bin/env python3
"""Score a model on picking which stored memories bear on a task.

The point is not similarity. Cosine already does similarity, and on 2026-09-09 that put a mail
push-notification lesson in front of a CI monitor event fifteen times. This measures whether a model can
tell "about the same words" from "would change what I do", which is the only thing worth paying for.

Model-agnostic: any OpenAI-compatible /chat/completions endpoint.

    python3 run_eval.py --cases cases.example.json --memories memories.example.json   # the synthetic example
    python3 run_eval.py                                   # your own cases.json against the live store
    python3 run_eval.py --base-url http://127.0.0.1:1234/v1 --model some-other-model
    python3 run_eval.py --case push --verbose             # one case, show the raw reply

Scoring, per case:
    recall      must-ids the model found          (a miss is the expensive failure: memory exists, unused)
    violations  must_not-ids the model picked     ("*" means anything picked is a violation)
    extras      picked, not in must or allow      (noise, counted but not fatal)
A case passes when recall is complete and there are no violations.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
QDRANT = os.environ.get("LESSONS_QDRANT", "http://127.0.0.1:6333")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import qdrant_key  # noqa: E402

def canonical_prompt() -> str | None:
    """The production prompt, imported rather than copied: a divergence here is how the scope-filter bug
    survived a 35-case run that never sent a SCOPE line."""
    try:
        sys.path.insert(0, ROOT)
        import selector
        return selector.PROMPT.replace("{max_picks}", "3")
    except Exception:
        return None


FALLBACK_SYSTEM = ("You select stored engineering memories that would change what an engineer actually DOES on a "
          "given task. Being about the same subject is NOT enough: a memory qualifies only if ignoring it "
          "would lead to worse or slower work on THIS task. Pick at most 3. If none qualify, answer "
          "exactly NONE.\n"
          "Answer with ids only, comma separated, nothing else. No brackets, no prose.\n\n"
          "MEMORIES:\n{index}")


def post(url: str, body: dict, headers: dict | None = None, timeout: float = 900):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def build_index(trigger_chars: int, rule_chars: int, memories: str | None = None) -> tuple[str, int]:
    """Uses the production builder when it can be imported. A hand-rolled copy here once omitted the
    scope field while the prompt talked about scope, and the eval passed a case production failed.
    memories: a JSON file of memory rows ({"memories": [...]}) to use instead of the live store."""
    if memories:
        rows = json.load(open(memories))["memories"]
    else:
        pts = post(f"{QDRANT}/collections/lessons/points/scroll", {"limit": 1000, "with_payload": True},
                   headers=qdrant_key.headers())["result"]["points"]
        rows = [{"id": p["id"], **p["payload"]} for p in pts]
    try:
        sys.path.insert(0, ROOT)
        import selector
        selector.TRIGGER_CHARS, selector.RULE_CHARS = trigger_chars, rule_chars
        idx = selector.build_index(rows)
        return idx, (idx.count("\n[") + 1 if idx else 0)
    except Exception:
        lines = []
        for r in rows:
            if r.get("status") != "active" or r.get("kind") == "note":
                continue
            lines.append(f"[{r['id'][:8]}] ({r.get('kind')}, {r.get('scope')}) "
                         f"WHEN: {(r.get('trigger') or '')[:trigger_chars]}\n"
                         f"     DO: {(r.get('rule') or '')[:rule_chars]}")
        lines.sort()
        return "\n".join(lines), len(lines)


def ask(base_url: str, model: str, key: str, system: str, task: str, max_tokens: int):
    body = {"model": model, "max_tokens": max_tokens, "temperature": 0.0,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": task}],
            "reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}}
    headers = {"Authorization": "Bearer " + key} if key else {}
    t0 = time.time()
    d = post(base_url.rstrip("/") + "/chat/completions", body, headers)
    return time.time() - t0, (d["choices"][0]["message"].get("content") or ""), d.get("usage", {})


def parse_ids(text: str) -> list[str]:
    if re.search(r"\bNONE\b", text, re.I) and not re.search(r"[0-9a-f]{8}", text):
        return []
    return list(dict.fromkeys(re.findall(r"\b[0-9a-f]{8}\b", text)))


def main() -> int:
    ap = argparse.ArgumentParser()
    sys.path.insert(0, ROOT)
    import selector
    ap.add_argument("--base-url", default=os.environ.get("LESSONS_EVAL_URL") or selector.lm_studio_url())
    ap.add_argument("--model", default=os.environ.get("LESSONS_EVAL_MODEL", "qwen/qwen3.8-27b"))
    ap.add_argument("--key-file", default=os.path.join(ROOT, ".llm_key"))
    ap.add_argument("--cases", default=os.path.join(HERE, "cases.json"),
                    help="labelled cases (default: your own eval/cases.json; cases.example.json is a synthetic set)")
    ap.add_argument("--memories", help="memory rows to index instead of the live store (memories.example.json)")
    ap.add_argument("--case", help="run one case id")
    ap.add_argument("--trigger-chars", type=int, default=150)
    ap.add_argument("--rule-chars", type=int, default=300)
    ap.add_argument("--max-tokens", type=int, default=40)
    ap.add_argument("--prompt-file", help="system prompt template file containing {index}; "
                                          "hold this constant when comparing models")
    ap.add_argument("--scope", default="repo:monorepo, global",
                    help="SCOPE line sent with every case unless the case overrides it; the server "
                         "always sends one, so the eval must too")
    ap.add_argument("--send-scope", action="store_true",
                    help="prepend a SCOPE line, as an earlier build did; kept so the regression that "
                         "removing it fixed stays measurable")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--json-out", help="write per-case results here")
    a = ap.parse_args()

    key = ""
    if os.path.exists(a.key_file):
        key = open(a.key_file).read().strip()

    if not os.path.exists(a.cases):
        print(f"no cases file {a.cases}: label your own (see README.md) or pass --cases cases.example.json "
              f"--memories memories.example.json")
        return 2
    index, n_records = build_index(a.trigger_chars, a.rule_chars, a.memories)
    template = open(a.prompt_file).read() if a.prompt_file else (canonical_prompt() or FALLBACK_SYSTEM)
    system = template.replace("{index}", index).replace("{max_picks}", "3")
    cases = json.load(open(a.cases))["cases"]
    if a.case:
        cases = [c for c in cases if c["id"] == a.case]
        if not cases:
            print(f"no case {a.case!r}")
            return 2

    print(f"model      : {a.model}")
    print(f"endpoint   : {a.base_url}")
    print(f"index      : {n_records} records, ~{len(system)//4} tok "
          f"(trigger {a.trigger_chars} / rule {a.rule_chars} chars)")
    print(f"prompt     : {a.prompt_file or 'selector.py (production)'}")
    print(f"scope line : {'sent' if a.send_scope else 'not sent (production)'}")
    print(f"cases      : {len(cases)}\n")
    print(f"{'case':24}{'ok':4}{'sec':>6}  picked / expected")
    print("-" * 96)

    results, times = [], []
    for c in cases:
        try:
            scope = c.get("scope", a.scope)
            try:
                sys.path.insert(0, ROOT)
                import selector
                task = selector.user_message(c["task"], c.get("context"))   # exactly what production sends
            except Exception:
                task = f"TASK: {c['task']}" + (f"\n\nCONTEXT:\n{c['context']}" if c.get("context") else "")
            if a.send_scope:
                task = f"SCOPE: {scope}\n" + task
            dt, raw, usage = ask(a.base_url, a.model, key, system, task, a.max_tokens)
        except Exception as e:
            print(f"{c['id']:24}{'ERR':4}{'':>6}  {e}")
            results.append({"id": c["id"], "error": str(e)})
            continue
        picked = parse_ids(raw)
        must, allow, must_not = set(c.get("must", [])), set(c.get("allow", [])), set(c.get("must_not", []))
        missed = [m for m in must if m not in picked]
        if "*" in must_not:
            violations = list(picked)
        else:
            violations = [p for p in picked if p in must_not]
        extras = [p for p in picked if p not in must and p not in allow and p not in violations]
        ok = not missed and not violations
        times.append(dt)
        results.append({"id": c["id"], "ok": ok, "sec": round(dt, 2), "picked": picked,
                        "missed": missed, "violations": violations, "extras": extras, "raw": raw.strip()})
        flag = "ok " if ok else ("MISS" if missed else "FP  ")
        detail = ",".join(picked) or "NONE"
        if missed:
            detail += f"   MISSED:{','.join(missed)}"
        if violations:
            detail += f"   FALSE-POS:{','.join(violations)}"
        if extras and a.verbose:
            detail += f"   extra:{','.join(extras)}"
        print(f"{c['id']:24}{flag:4}{dt:6.2f}  {detail}")
        if a.verbose:
            print(f"{'':34}raw: {' '.join(raw.split())[:120]}")

    scored = [r for r in results if "ok" in r]
    passed = sum(1 for r in scored if r["ok"])
    n_must = sum(len(c.get("must", [])) for c in cases)
    n_found = n_must - sum(len(r["missed"]) for r in scored)
    n_viol = sum(len(r["violations"]) for r in scored)
    n_extra = sum(len(r["extras"]) for r in scored)
    print("-" * 96)
    print(f"passed        : {passed}/{len(scored)}  ({passed/max(len(scored),1):.0%})")
    print(f"recall        : {n_found}/{n_must} required memories found ({n_found/max(n_must,1):.0%})")
    print(f"false positives: {n_viol}   (picked something explicitly labelled wrong)")
    print(f"extras        : {n_extra}   (picked, neither required nor whitelisted)")
    if times:
        print(f"latency       : first {times[0]:.2f}s (cold prefill), "
              f"median {statistics.median(times[1:] or times):.2f}s, max {max(times[1:] or times):.2f}s")
    if a.json_out:
        json.dump({"model": a.model, "base_url": a.base_url, "records": n_records,
                   "passed": passed, "of": len(scored), "recall": [n_found, n_must],
                   "false_positives": n_viol, "extras": n_extra, "results": results},
                  open(a.json_out, "w"), indent=1)
        print(f"written       : {a.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
