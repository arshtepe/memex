# Mining transcripts into memories

Manual loop used for the first import (2026-09-07), rerunnable weekly.

1. Extract human-authored user messages from the last 7 days of Claude Code transcripts
   (skips tool results, system reminders, subagent logs):

       python3 ~/.memex/memex/tools/extract_user.py     # writes user_msgs.txt in cwd

   Filter to likely-lesson messages (corrections, rules, "don't", "why", "instead", long messages)
   before reading; a session model then distills them into memories by kind.

2. Write the distilled memories as JSON (see import-2026-09-07.json for the shape: kind, scope,
   tags, trigger, rule, evidence, optional verify).

3. Import through the server's own do_record so the duplicate check applies:

       cat memories.json | docker exec -i "$(cd ~/.memex/memex && docker compose ps -q lessons)" python -c "$(cat ~/.memex/memex/tools/import_memories.py)"

   Rows refused as duplicates are printed with the existing memory they matched.

Rules that made the first import useful: one memory per situation; trigger is the situation,
rule is specific enough to be falsifiable; evidence quotes Artem with a date; facts carry a
verify command; skills become `reference` memories whose trigger is "when to load the skill".

## Logs: what the system is actually doing

Two files in `../logs/`, one JSON line per event:

- `events.jsonl` — the server. Every MCP tool call (`tool.*`), every hook-facing route (`http.context`,
  `http.prompt`, `http.note`, `http.gc`), every selector model call and index build. Recall events carry
  `path` (selector / cosine) and, for cosine, `reason` (`kind_filter`, `selector_unavailable`).
- `hooks.jsonl` — the hooks, written on the host. Every hook run records its `decision`, including the ones
  that never reach the server (`skipped_machine`, `no_trigger`, `skipped_thin`), and is the only witness
  when the server is down.

Both carry a 12-char `session`, so one chat can be read end to end:

    python3 events.py                  # 24h summary
    python3 events.py --since 2h
    python3 events.py --session 58fae4c7
    python3 events.py --errors
    python3 events.py --tail 40

Free text is never logged whole: a redacted 240-char preview, its length, and a sha1. Rotation is by size
(20 MB server, 10 MB hooks).
