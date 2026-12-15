# Memory selection eval

Measures whether a model can tell "about the same words" from "would change what I do" when picking
stored memories for a task. Cosine similarity cannot: on 2026-09-09 it put a mail push-notification
lesson in front of a CI monitor event fifteen times, at 0.70.

## Run

Try it on the synthetic example (no memory store needed, only a model endpoint):

    python3 run_eval.py --cases cases.example.json --memories memories.example.json

Against your own store (reads Qdrant on 127.0.0.1:6333 with the key from `.env`), with your own labels:

    python3 run_eval.py                                    # eval/cases.json, LM Studio URL from .env
    python3 run_eval.py --prompt-file prompts/balanced.txt --json-out results-<model>.json

Any OpenAI-compatible endpoint:

    python3 run_eval.py --base-url http://127.0.0.1:1234/v1 --model <id> --key-file <path>

`--key-file` defaults to `../.llm_key` (mode 600, gitignored). Omit it for an unauthenticated server.

**Hold the prompt constant when comparing models.** On the original author's store the prompt moved one model
from 74% to 94%, which is larger than most model-to-model differences you are likely to be measuring.

## Files

- `cases.example.json` + `memories.example.json`: a small synthetic set showing the format. `must` = has to be
  picked, `must_not` = picking it is a false positive (`"*"` means anything picked is), `allow` = acceptable
  extras, neither required nor penalised. Optional `scope` and `context` per case.
- `cases.json` (gitignored): your own labelled cases, written against your live store's memory ids.
- `prompts/strict.txt`: precision-first. Over-refuses: answers NONE on cases with an obvious answer.
- `prompts/balanced.txt`: says explicitly that missing a memory is worse than one extra, and gives the two
  keyword traps as examples.
- `results-*.json` (gitignored): per-case output from `--json-out`, for comparison across models.
- `judge_cases.example.json`: the format of hand labels for `tools/judge_feedback.py --validate`
  (reads `eval/judge_cases.json`) and `eval/score_judge.py` (reads `eval/judge_cases_v2.json`). Both are yours to
  write from your own logged deliveries; `judge_feedback.py --sheet <path>` writes a blind labelling sheet to start from.

## Making your own cases

Take them from real incidents, so the label is what a session actually needed: a task text (the prompt as the
user typed it), and the 8-char ids of the memories that should have reached it. Add three kinds on purpose:
**positives** from incidents, **TRAP-** cases that share a keyword with a memory that must not be selected
(a CI "notification" against a mail-notification lesson, a browser cache against a Redis cache lesson), and
**NEG-** cases that should return nothing at all. **CTX-** cases carry a `context` and test that a short prompt
("push it") resolves against the session, and that context alone never causes a pick.

When a memory is superseded its id changes, so a case can start failing because the store moved rather than
because the model did. Check the id still exists before blaming the model.

## What to expect

Cold prefill of a ~10k-token index takes about 10s on a local 27B model; every call after that reuses the
cached prefix and lands in about half a second. Writing a memory changes the index and invalidates that cache.

Failures where the model picked a near-duplicate of the labelled answer usually mean the store is ambiguous,
not the model: the daily review flags such pairs as duplicates.
