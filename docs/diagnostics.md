# Diagnostic log

When memex misbehaves for you, the maintainers need to see what it did: which memories went to which session, how
they were picked, which hook decided what, what a check-in cost. The full logs hold your prompts, notes, paths and
account names, so they never leave your machine. The diagnostic log is a reduced copy you can send.

## What it is

Every hook run and every server event writes one extra line to `logs/diag/YYYY-MM-DD.<hooks|server>.jsonl`.
Day files older than 7 days are deleted. The folder is readable only by you (0700, files 0600).

A line keeps only fields whose kind is on an allowlist (`diag.py`):

| kept | how | example |
|---|---|---|
| numbers and booleans | as they are | `ms`, `text_len`, `turn_cache_read`, `inj_note` |
| labels set by memex code | short machine labels only; free-text values become `other` or are dropped | `decision: skipped_machine`, `path: selector`, `outcome: not_used` |
| errors | the exception class only, never the message | `TimeoutError` |
| memory ids | the first 8 hex characters | `3f7e46ac` |
| session, scope, account, device, domain | a keyed hash; the key (`logs/diag/.key`) never leaves your machine | `repo#5c1e09ab`, `s#0b7f22c1` |

Everything else is dropped: prompt and note previews, text hashes, paths, report tails, model output. The same
repo gets the same tag in every line, so sessions and scopes can be followed, but a name cannot be read back or
guessed from its tag.

What the lines answer, among others:

- **prompt** (`hook: user_prompt`, `event: http.prompt`): where the prompt came from (`prompt_source`: typed,
  cross_session, task-notification, ...), how memories were picked (`path`: selector or cosine, `outage_block`),
  which ids were delivered, latency.
- **notes written by hooks** (`event: http.note`, `id`, `session`): the handoff written at compaction and session
  end. Constraint capture from prompts was removed on 2026-12-18; `constraints_captured` stays in the allowed
  fields so older logs still export.
- **session start** (`event: http.context`): how many notes, rules and facts were shown, and which notes
  (`note_ids`, `inj_note_auto`); joined with `http.note` this tells a session's own notes from another session's.
  `own_handoff` and `own_handoff_scope` name the session's own handoff when one came back (from any scope, after a
  compaction or resume), and the hook's `own_handoff_chars` how much of it was printed after the trim.
- **turn end** (`hook: stop_gate`, `stop_feedback`): whether the memory check-in was asked or why not, the ids
  pending, what the gate inferred per memory (`feedback_followed`, `feedback_missed`, `feedback_unknown_ids`),
  and the turn's API usage (`turn_kind`: prompt, checkin, stop_hook, notification; `turn_calls`, `turn_input`,
  `turn_cache_read`, `turn_cache_write`, `turn_output`).
- **feedback** (`event: tool.lesson_feedback`): memory id and outcome.
- **health** (`event: selector.box`, `selector.call`, `selector.via`): model state, errors by class, latency.

## Sending it

```bash
python3 ~/.memex/memex/tools/diag_export.py
```

This writes `memex-diag-<date>.jsonl` in the current folder (last 7 days; `--days N` for fewer). Before writing,
it checks every line against the allowlist again; if any line fails, it writes nothing and says which lines.
It prints a summary that lists every text value in the file, so you can see exactly what you would send. Nothing
is uploaded: send the file yourself.

## Turning it off

Set `MEMEX_DIAG=0` in the environment of Claude Code (for the hooks) and in `.env` (for the server), then delete
`logs/diag/`. `MEMEX_DIAG_DIR` moves it elsewhere.
