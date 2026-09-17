---
name: memory-daily-review
description: Every day at noon: reviews yesterday's memory metrics and sessions, and updates the memory store itself without waiting for Artem.
---

Review Artem's local memory system for YESTERDAY, update the memory store yourself, prepare code fixes on a branch, and
report what you did. Artem asked (2026-09-14) that this job update memories automatically and not wait for his
feedback: apply the memory changes in this run, then report them. This runs on a schedule with no memory of any
previous conversation, so everything you need is below.

## What the system is

A personal memory store for Claude Code, at `~/.claude/lessons-mem0`. A Docker stack (Qdrant + an MCP server on
127.0.0.1:8765) holds records of kinds: `preference`, `lesson`, `finding`, `fact`, `procedure`, `reference`, `note`.
Hooks inject a block at session start (`/context`), memories at prompt time (`/prompt`), rules at their action (path
guard), and at a stop a gate checks required steps. Two hooks currently run logged-only (shadow): `phase_recall` (memory
re-selected when work changes phase or a command fails) and `stop_gate` (required steps a finished turn skipped).

Two distinctions matter:
- `lesson` = a correction to how Claude works, portable to any repo. Injected every session, so it must stay a small set.
- `finding` = how one specific system behaves, learned by investigation. Never injected, only recalled. Uncapped.
The test when recording: would this still change what I do in a repo I have never seen? Yes: lesson. No: finding.

## Step 1: get the numbers

    python3 ~/.claude/lessons-mem0/tools/daily_review.py --no-llm --stdout

It writes `~/.claude/lessons-mem0/reports/<yesterday>.md` and `latest.md`. If it fails because the Docker stack is
down, say so in one line and stop. Do not start it.

Also summarise yesterday's shadow hooks from `~/.claude/lessons-mem0/logs/hooks.jsonl` (JSON lines; `hook`, `decision`,
`ts`): for `stop_gate`, how many stops were `would_block` and which `rules` fired; for `phase_recall`, lookups by `kind`,
how many returned `ids` (`would_show`), and any `server_error` or `skipped` decisions. One short paragraph.

Then bring skill memories in line with the skills installed on this machine (one reference memory per skill, so memory
selection can suggest it):

    python3 ~/.claude/lessons-mem0/tools/sync_skills.py --apply

Report its record / adopt / refresh / retire lines in one sentence in Step 6.

## Step 2: compare against history

Read the two or three previous reports in `~/.claude/lessons-mem0/reports/`. A direction means more than one day's number.

## Step 3: find what Artem had to correct yesterday

Read yesterday's Claude Code sessions: `~/.claude/projects/*/*.jsonl` with entries timestamped yesterday (skip
`isSidechain` entries and this job's own sessions). Look only at messages Artem typed (type `user`, text content, not
starting with `<`, `Stop hook`, or `[Request interrupted`). A correction is a message pointing out something the
session missed, got wrong, or should have done ("did you check", "you should", "why did you", "don't ask me", "stop
guessing", "follow the flow"). New requests and plain questions are not corrections.

For each correction, decide in this order:
1. **Already covered and in context, still broken:** note it for the report (a delivery or enforcement problem, not a
   wording problem). Change the memory only if its wording is actually unclear.
2. **Covered by a memory that says it incompletely or wrongly:** supersede that memory with the fix folded in.
3. **Not covered:** record a new memory (`lesson_record`), kind chosen by the test above, `provenance="observed"`,
   evidence naming the session id and date and quoting Artem's words. Check `lessons_recall(situation, scope="all")`
   first so you update instead of duplicating.
4. **A standing instruction from Artem** ("always", "never", "save to memory", "don't ask me"): make sure memory holds it
   in his words.

## Step 3b: check the memories that can have stopped being true

    python3 ~/.claude/lessons-mem0/tools/volatile_sweep.py

Every memory carries a class (`ages`) saying how it can stop being true: `durable` (a practice, does not rot),
`source-bound` (true while some code, config or version stays put), `snapshot` (a moment that drifts on its own),
`historical` (a dated result, still true but maybe no longer relevant). The sweep takes the non-durable ones past their
window, runs each one's CHECK read-only in the repo its scope names, and prints three groups. Note that it reads the
live store: it changes nothing by itself.

- **CHECK FAILED**: the memory claims something that is not true here any more. Read it, confirm the failure yourself
  (the sweep only runs one command), and in Step 4 supersede it with what is true now, or retire it if it no longer has
  a subject. A failure is not proof on its own: a missing checkout or a stopped container fails a CHECK that is still
  correct, and those are worth a line in "Left open", not a rewrite.
- **still true**: nothing to do. It has been re-confirmed by the run itself.
- **cannot be checked**: no CHECK line, or one this sweep will not run. If the claim is easy to check another way, do
  it and fold the result in; if the memory would be checkable with a one-line CHECK, add it with the supersede. Do not
  invent a CHECK you have not run.

Also look at memories whose class looks wrong (a standing rule marked `snapshot`, a one-off measurement marked
`durable`): the class is part of the memory, so fix it in the same supersede.

## Step 3c: memory hygiene

    python3 ~/.claude/lessons-mem0/tools/memory_hygiene.py

It lists what in the store needs a judgement: memories with no `ages` class, WHENs that read like a title or hold the
rule instead of the situation, rules over the length limit or cut off at import, odd scopes, and memories written or
changed in the last two days. Work through it in this run, within these daily caps, oldest problems first:

- **unclassified** (up to 40): memories whose class nobody decided (no class, or the kind's default). Decide the class with the rubric in `lesson_record`'s description (the counterfactual
  question: what would have to change for this to stop being true?) and apply it with `lesson_classify(id, ages,
  breaks_when)`. This changes metadata only: no new id, no history lost. Do not supersede just to classify.
- **when_titles** (up to 10): rewrite the WHEN as the situation a session is in when the memory applies, keeping DO
  word for word (`lesson_supersede` with the same rule and a new trigger). If the WHEN already reads as a situation
  (the check is a heuristic), `lesson_classify(id, when_ok=true)` so it is not listed again.
- **long_rules** (up to 5): never shorten by dropping facts. A rule cut off at import: restore the full text from the
  source its WHY names. A lesson, preference or fact over the limit (they reach every session unasked): split it into
  focused memories, each with its own WHEN, keeping every command, path and id. Findings are not length-checked: they
  are recalled only when they fit. (2026-09-17: a model asked to trim 12 findings to 2,400 chars dropped 30-70% of
  their commands, paths and ids; the trims were thrown away.)
- **odd_scopes**: fix the scope. `dir:<folder>` is a valid scope (a folder with no git repo), not an odd one.
- **recent_changes** (all): read WHEN, DO and WRONG of each together. WRONG is the belief that proved false, so a
  WRONG line saying "never X" beside a DO allowing X is consistent, not a contradiction. A DO that gives two orders that
  cannot both be followed, or a WHEN the DO cannot apply to, is a contradiction: fix it with a supersede. On 2026-09-15 a prod-token memory whose NOT forbade
  what its WHEN allowed made a session ask again for something Artem had already approved.

Report the counts before and after in Step 6 under `## Hygiene`.

## Step 4: update the memory store (apply, do not wait)

Apply at most 20 changes per run: `lesson_supersede` for changes, `lesson_record` for new memories. Never delete: a
supersede keeps the old version and its history, so any change can be undone. Also fold in:
- **What the sweep found** in Step 3b, once you have confirmed the failure yourself.
- **Suggested edits** from the report's "Feedback that asks for an edit" section.
- **Stale findings:** a defect whose fix has merged, a number that has moved.
- **Genuine duplicates:** supersede the weaker into the stronger, keeping both contents.
- **Rule conflicts:** settle them yourself using Artem's most recent explicit instruction on the subject (quote it with
  session id and date in the supersede reason). Only when there is no instruction to go by, leave it and list it.

Rules for every change:
- Verify before you change: check against the repo files, `git log` in the repo the memory names
  (~/Projects/speechify/platform, ~/Projects/speechify/agents/platform/*, ~/Projects/wywallet-full/*), the transcripts,
  or the memory system's logs. If you cannot check a claim, write it as "observed by session <id>, <date>". Never
  present an unchecked claim as verified.
- Never loosen a rule that guards against destructive actions, production writes, deploys, secrets or credentials, or
  spending, unless Artem's own later message explicitly lifts it; quote that message in the reason.
- Keep each memory about as long as it was: fold additions in, do not append a history.
- Do not touch notes. Do not use `lesson_feedback` or `note_record`.

## Step 5: prepare code fixes on a branch (never live)

If a code change has a clear fix (a hook, `server.py`, `selector.py`, a tool), prepare at most two:

    cd ~/.claude/lessons-mem0
    git worktree add -B review/<yesterday> ~/.claude/lessons-mem0-review-<yesterday> main

Edit ONLY inside that worktree: files under `~/.claude/lessons-mem0` are live in every open session the moment they
change. Add tests, then run `tests/run.sh` from the worktree. Commit on the branch only if every stage passes; plain
commit messages, no co-author or Claude attribution. Do not merge, deploy, or restart the live server.

## Step 6: write it down and report

Replace the `## What to improve` section at the end of `reports/<yesterday>.md` (and `latest.md`, identically) with:
- `## Verdict`: the one number that matters most and why; anything trending badly.
- `## Shadow hooks`: the Step 1 paragraph.
- `## Corrections yesterday`: one line each: session, what Artem corrected, and what you did (updated <id>, recorded
  <id>, already covered and in context).
- `## Changes made`: one line per change: old id -> new id (or new id), what changed, the source you checked.
- `## Hygiene`: the worklist counts before and after, and one line per WHEN rewrite, trim or contradiction fixed.
- `## Aged out`: the sweep's counts (looked at / still true / failed / cannot check), and one line per memory whose
  CHECK failed saying what you did about it.
- `## Ready to merge`: branch, what it fixes, the last line of `tests/run.sh` (or "nothing prepared").
- `## Left open`: only conflicts with no instruction to settle them, and anything a rule above forbade.

Then give Artem a short summary: what you changed in memory, the corrections that memory already covered but were still
broken, what is ready to merge. A few sentences plus a short list.

## Constraints

- Allowed writes: the two report files, `tools/sync_skills.py --apply` in Step 1, `lesson_supersede`, `lesson_record` and `lesson_classify` within Steps 3c and 4, the review worktree and its
  branch, and the test server that `tests/run.sh` starts. Nothing else. (`tools/volatile_sweep.py` in Step 3b writes
  nothing and runs only read-only commands.)
- Never edit `~/.claude/lessons-mem0` directly, `CLAUDE.md`, settings, or the live Docker stack; never deploy or merge.
- Do not run `claude` or any nested Claude CLI invocation, and do not set `CLAUDE_CONFIG_DIR`.
- Do not read credentials, keys, tokens or `.env` values into the output. Redact any that would appear.
- No cloud CLI (gcloud, gsutil, bq, firebase): check against local repos, transcripts and logs only.
- Do not use the LAN LLM box (LM Studio) for this review: live sessions depend on it.
