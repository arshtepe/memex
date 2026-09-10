# Memory selection eval

Measures whether a model can tell "about the same words" from "would change what I do" when picking
stored memories for a task. Cosine similarity cannot: on 2026-09-09 it put a Gmail push-notification
lesson in front of a CI monitor event fifteen times, at 0.70.

## Run

    python3 run_eval.py                                    # LAN server, qwen3.8-27b, built-in prompt
    python3 run_eval.py --prompt-file prompts/balanced.txt --json-out results-<model>.json

Any OpenAI-compatible endpoint:

    python3 run_eval.py --base-url http://127.0.0.1:1234/v1 --model <id> --key-file <path>

`--key-file` defaults to `../.llm_key` (mode 600, gitignored). Omit it for an unauthenticated server.

**Hold the prompt constant when comparing models.** The prompt moved this model from 74% to 94%, which
is larger than most model-to-model differences you are likely to be measuring.

## Files

- `cases.json` — 35 labelled cases. `must` = has to be picked, `must_not` = picking it is a false
  positive (`"*"` means anything picked is), `allow` = acceptable extras, neither required nor penalised.
- `prompts/strict.txt` — precision-first. Over-refuses: answers NONE on cases with an obvious answer.
- `prompts/balanced.txt` — the one that works. Says explicitly that missing a memory is worse than one
  extra, and gives the two keyword traps as examples.
- `results-*.json` — per-case output, kept for comparison across models.

## Case design

Three groups. **Positives** (28) come from real incidents, so the label is what a session actually
needed. **TRAP-** cases share a keyword with a memory that must not be selected: a CI "notification"
against the Gmail notification lesson, a browser cache against the Redis cache lesson. **NEG-** cases
should return nothing at all.

Cases labelled from the live store as of 2026-09-09, 89 active records. When a memory is superseded its
id changes, so a case can start failing because the store moved rather than because the model did. Check
the id still exists before blaming the model.

## Baseline: qwen3.8-27b via LM Studio on the LAN box, 2026-09-09

| prompt | passed | recall | false positives | warm latency |
|---|---|---|---|---|
| strict | 26/35 (74%) | 21/29 (72%) | 1 | 0.46s median |
| balanced | **33/35 (94%)** | **27/29 (93%)** | **0** | 0.52s median |

Cold prefill of the ~9.4k-token index is about 10s; every call after that reuses the cached prefix and
lands in half a second. Writing a memory changes the index and invalidates that cache.

The two remaining failures are both cases where the model picked a near-duplicate of the labelled
answer: `400fb539` instead of `c03f0908`, and `510df6c3` instead of `b3c6d803`. The daily review had
already flagged both pairs as duplicates, at 0.835 and 0.845 cosine. The store is ambiguous there, not
the model.
