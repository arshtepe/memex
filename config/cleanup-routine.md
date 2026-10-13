Weekly cleanup of Artem's memex memory store (the `lessons` MCP server). Fix the store yourself in this run, then
report what you changed. Artem asked for this to run automatically (2026-10-13); apply changes, do not wait for him,
and ask only about real decisions. This run has no memory of earlier conversations: everything you need is here.

Budget: at most 25 memories handled in this run. Do NOT read chat transcripts; the worklist is the input. This job
replaces a daily review that was turned off because reading every chat with Opus cost about 1M tokens a run.

## 1. Get the worklist

    python3.14 ~/.memex/memex/tools/cleanup_worklist.py
    python3.14 ~/.memex/memex/tools/volatile_sweep.py --json --limit 60

If the first command fails because the memory server is down, say so in one line and stop; do not start or restart
anything. From the second, keep only entries whose `verdict` is `CHECK FAILED`. A CHECK that passes proves one detail,
not the claim: never count a pass as confirmation.

## 2. Decide each item

Fetch each memory in full with `lessons_get(ids=[...])` before deciding. Take items in this order and stop at 25:
`retired_scope_leftovers`, `contradicted_recently`, `duplicates`, failed CHECKs, `low_confidence`, `stale_facts`.

- `retired_scope_leftovers`: the project is finished and its memories were archived on Artem's request.
  `lesson_archive(id, why)`.
- `contradicted_recently`: read the contradiction note. If the world moved on, `lesson_supersede` with the new value and
  keep every still-true line. If the memory no longer applies but is worth keeping, `lesson_archive`. If it was wrong
  from the start, `lesson_reject`. If the note itself was misattributed (it says so, or a later confirmation answers
  it), leave the memory alone and say so in the report.
- `duplicates`: fold the weaker into the stronger with `lesson_supersede` on the stronger (keep every still-true line
  of both), then `lesson_archive` the other with "folded into <id>".
- Failed CHECK, `low_confidence`, `stale_facts`: verify against the source that settles it (the repo, the command, the
  doc). Still true: `lesson_feedback(id, "confirmed", source=<what you ran>)`. Changed: `lesson_supersede`. No longer
  relevant: `lesson_archive`. If you cannot check it from this machine, leave it and list it in the report.
- `awaiting_approval`: never approve or reject; list them for Artem.

Rules for every change: archive anything that is no longer relevant but true (it stays on disk); reject only what is
wrong. Never delete. A memory's `said` line (Artem's own words) must survive a supersede. Do not change memories
outside the worklist.

Verification that needs reading code, logs or running commands goes to subagents, not this session: spawn them with
the Agent tool, `model: "sonnet"`, about 5 items each, read-only, each returning a verdict per id with the evidence.
Use `model: "opus"` only for an item where Sonnet's verdicts disagree or the evidence is contradictory. Apply the
changes yourself after reading their verdicts.

If a hook asks you to spawn the memory picker, do it once for this run and carry on.

## 3. Report

Write `~/.memex/memex/reports/cleanup-<today YYYY-MM-DD>.md` and reply with the same content: the worklist counts, then
one line per memory you changed (id, action, why), what you could not check, and the proposed memories waiting for
Artem. No em dashes. Keep it short.
