#!/usr/bin/env python3
"""Thin client for the local model on host Ollama.

Used by the offline jobs only: mining correction episodes into proposed memories, summarising a
session into a handoff note, and proposing merges. Never in the write path of a live session, and
never able to approve its own output: everything it produces lands as status=proposed.

usage:
  local_llm.py --check
  local_llm.py --prompt-file p.txt --input-file big.txt [--json] [--effort low|medium|high]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

# LM Studio, because it runs MLX natively on Apple Silicon and is a common place for local models to live.
# Any OpenAI-compatible server works; point LESSONS_LLM_URL elsewhere to switch.
BASE = os.environ.get("LESSONS_LLM_URL", "http://127.0.0.1:1234/v1")
MODEL = os.environ.get("LESSONS_LOCAL_MODEL", "")   # empty = whatever model is loaded
# Ollama defaults num_ctx to 4096 and silently truncates, so it must be set explicitly. But setting it
# to the model maximum allocates a KV cache for 262k tokens on EVERY call, which on a 32GB machine
# holding 18GB of weights is what turns a fast model into a swapping one. Size it to the actual input.
MAX_CTX = int(os.environ.get("LESSONS_MAX_CTX", "262144"))
MIN_CTX = 4096


def loaded_models() -> list[str]:
    with urllib.request.urlopen(f"{BASE}/models", timeout=5) as r:
        return [m["id"] for m in json.loads(r.read().decode()).get("data", [])]


def pick_model() -> str:
    """The configured model, else the loaded one. LM Studio serves what the user has loaded."""
    have = loaded_models()
    if MODEL:
        if MODEL not in have:
            raise RuntimeError(f"{MODEL} not loaded in LM Studio; loaded: {', '.join(have) or 'nothing'}")
        return MODEL
    chat = [m for m in have if "embed" not in m.lower()]
    if not chat:
        raise RuntimeError("no chat model loaded in LM Studio")
    return chat[0]


def available() -> tuple[bool, str]:
    try:
        have = loaded_models()
    except Exception as e:  # noqa: BLE001
        return False, f"no LM Studio server at {BASE}: {e}\n  start it with: lms server start"
    try:
        return True, f"using '{pick_model()}'; loaded: {', '.join(have)}"
    except RuntimeError as e:
        return False, str(e)


def fit_ctx(prompt: str, reserve: int = 4096) -> int:
    """Smallest power-of-two window that holds this prompt plus room to answer."""
    need = len(prompt) // 3 + reserve          # ~3 chars/token is a safe overestimate
    n = MIN_CTX
    while n < need and n < MAX_CTX:
        n *= 2
    return min(n, MAX_CTX)


def generate(prompt: str, effort: str = "low", num_ctx: int | None = None, timeout: int = 3600) -> dict:
    """One non-streaming completion against an OpenAI-compatible endpoint."""
    model = pick_model()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "stream": False,
    }
    # Qwen3.8 thinks by default, and it thinks a LOT: measured 599 reasoning tokens to answer a question
    # whose reply was 10 tokens. At 3-5 tok/s on this machine that is minutes of pure overhead per call.
    # Extraction wants none of it; consolidation judgement wants some.
    if effort == "low":
        body["reasoning_effort"] = "none"
        body["chat_template_kwargs"] = {"enable_thinking": False}
    else:
        body["reasoning_effort"] = effort
    req = urllib.request.Request(f"{BASE}/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read().decode())
    wall = round(time.time() - t0, 1)
    usage = out.get("usage") or {}
    text = ((out.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    return {
        "text": strip_thinking(text),
        "model": model,
        "wall_s": wall,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "output_tokens": usage.get("completion_tokens", 0),
        "decode_tok_s": round(usage.get("completion_tokens", 0) / wall, 1) if wall else None,
    }


def strip_thinking(text: str) -> str:
    """Reasoning models emit <think> blocks; nothing downstream wants them."""
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


def extract_json_array(text: str):
    """Models wrap JSON in prose or fences however they feel. Take the outermost array."""
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S)
    raw = fence.group(1) if fence else None
    if raw is None:
        m = re.search(r"\[\s*\{.*\}\s*\]", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        raise ValueError("no JSON array found in model output")
    return json.loads(raw)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--prompt-file")
    ap.add_argument("--input-file")
    ap.add_argument("--effort", default="low", choices=["low", "medium", "high"])
    ap.add_argument("--json", action="store_true", help="parse a JSON array out of the reply")
    ap.add_argument("--num-ctx", type=int)
    ap.add_argument("--stats", action="store_true", help="print timings to stderr")
    a = ap.parse_args()

    if a.check:
        ok, msg = available()
        print(msg)
        return 0 if ok else 1

    prompt = open(a.prompt_file).read() if a.prompt_file else ""
    if a.input_file:
        prompt += "\n\n" + open(a.input_file, errors="ignore").read()
    if not prompt.strip():
        print("nothing to send", file=sys.stderr)
        return 2

    res = generate(prompt, a.effort, a.num_ctx)
    if a.stats:
        print(f"[local_llm] {res['model']}: {res['prompt_tokens']} in / {res['output_tokens']} out "
              f"in {res['wall_s']}s ({res['decode_tok_s']} tok/s out)", file=sys.stderr)
    if a.json:
        print(json.dumps(extract_json_array(res["text"]), indent=1))
    else:
        print(res["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
