---
name: memory-daily-review
description: Reviews yesterday's lessons-memory metrics and reports what is worth changing.
---

Review the health of Artem's local memory system for YESTERDAY, fix what is safe to fix, prepare the rest, and report. This runs on a schedule with no memory of any previous conversation, so everything you need is below.

## What the system is

A personal memory store for Claude Code, at `~/.claude/lessons-mem0`. A Docker stack (Qdrant + an MCP server on 127.0.0.1:8765) holds records of kinds: `preference`, `lesson`, `finding`, `fact`, `procedure`, `reference`, `note`. Hooks inject a block at session start (`/context`), inject guardrails at prompt time (`/prompt`), and a Stop hook nags when a report claims completion without saying what actually ran.

Two distinctions matter when judging the numbers:
- `lesson` = a correction to how Claude works, portable to any repo. Injected every session, so it must stay a small set.
- `finding` = how one specific system behaves, learned by investigation. Never injected, only recalled. Uncapped.

## Step 1: get the numbers

Run exactly this and read all of it:

    python3 ~/.claude/lessons-mem0/tools/daily_review.py --no-llm --stdout

It writes `~/.claude/lessons-mem0/reports/<yesterday>.md` and `latest.md`, and prints the same content. It defaults to yesterday, which is what you want.

If the script fails because the Docker stack is down, say so plainly in one line and stop. Do not try to start it.

## Step 2: compare against history

List `~/.claude/lessons-mem0/reports/` and read the two or three previous reports. A single day's number means little; a direction means a lot. Watch particularly whether the session-start block token counts per scope are growing, and whether the feedback rate is moving.

## Step 3: judge

Do not restate the numbers back. Answer three things, briefly and concretely:

1. Which single number is the clearest sign something is wrong, and why.
2. The two changes most worth making, each named with the number that justifies it.
3. Anything that looks fine now but is trending badly.

Things that are known to go wrong here, so look for them specifically:
- **Feedback rate.** Records carry `times_recalled`, `times_helped`, `times_contradicted`. If recalls are high and feedback near zero, confidence never moves, garbage collection can only act on age, and a wrong memory survives its full 120 days. Zero contradictions across the whole store is a red flag, not a clean bill of health.
- **Prompt-time injections firing on machine turns** rather than on something Artem typed, and the same memory being injected more than once in one session. Both are pure waste.
- **Stop-hook blocks** where the report being blocked already stated its verification. The report shows how many blocks the current pattern still judges correct; a large gap means the pattern needs widening again.
- **Duplicate pairs** above 0.78 cosine. The write-time gate is 0.85, so anything between the two slipped through as a paraphrase of an existing record. Note when a pair is a genuine duplicate rather than two records that merely share a subject.
- **Findings that describe a defect with a fix already in flight.** These assert a live bug in the present tense and become confidently wrong the moment the fix merges.
- **Findings asserting a measured number with no `verify` command.** The number will drift and nothing will notice.
- **Note churn.** Auto-handoff notes that repeat the previous handoff add nothing and cost tokens in every session in that scope.

If nothing needs changing, say that plainly. Do not invent work to fill the report.

## Step 4: fix the memory store (you may, within these rules)

Apply at most 10 edits, each with `lesson_supersede` (never delete anything: a supersede keeps the old version and its
history, so every change can be undone). What to fix:
- **Suggested edits.** The report's "Feedback that asks for an edit" section lists notes sessions left while using a
  memory ("gap worth adding", "its CHECK says X but"). Fold each real addition into its memory.
- **Stale findings.** A finding that describes a defect whose fix has since merged, or a number that has moved.
- **Genuine duplicates.** Supersede the weaker record into the stronger one, keeping both records' content.

Rules for every edit:
- Verify before you change. Check the claim against its source in this run: the repo files, `git log` in the repo
  it names (~/Projects/speechify/platform, ~/Projects/speechify/agents/platform/*, ~/Projects/wywallet-full/*), or
  the memory system's own logs. If you cannot check it, fold it in labelled "observed by session <id>, <date>" and say
  so in the report. Never present an unchecked claim as verified.
- Never change a preference or lesson that records Artem's own instruction, and never resolve two conflicting rules
  yourself. List those under "Decisions for Artem".
- Do not touch notes. Do not use `lesson_record`, `note_record` or `lesson_feedback`.
- Keep each memory about as long as it was: fold the addition in, do not append a history. Start-block size grows
  every time a supersede adds a paragraph.

## Step 5: prepare code fixes on a branch (never live)

If the verdict names a code change with a clear fix (a hook, `server.py`, `selector.py`, a tool), prepare at most two:

    cd ~/.claude/lessons-mem0
    git worktree add -B review/<yesterday> ~/.claude/lessons-mem0-review-<yesterday> main

Edit ONLY inside that worktree. Never edit files under `~/.claude/lessons-mem0` itself: its hooks are live in every
open Claude session the moment a file changes. Add or update tests for what you change (tests/unit,
tests/server_unit, tests/integration), then run the full suite from the worktree:

    cd ~/.claude/lessons-mem0-review-<yesterday> && tests/run.sh

It builds a separate test server from the worktree's code and never touches the live one. Commit on the branch only
if every stage passes; plain commit messages, no co-author or Claude attribution. If a stage fails and you cannot fix
it, commit nothing and describe the fix instead. Do not merge, do not run `tools/deploy.sh`, do not rebuild or restart
the live server. Leave the worktree in place for Artem.

## Step 6: write it down and report

Replace the `## What to improve` section at the end of `~/.claude/lessons-mem0/reports/<yesterday>.md` with your
verdict, and make the same edit to `latest.md` so the two match. Under it add:
- `## Changes made`: one line per memory edit: old id -> new id, what changed, the source you checked.
- `## Ready to merge`: branch, what it fixes, and the last line of `tests/run.sh` (or "nothing prepared").
- `## Decisions for Artem`: rule conflicts and anything you were not allowed to settle.

Then give Artem a short summary: the one number that matters most, what you changed, what is ready to merge, and what
needs his decision. A few sentences plus a short list. Lead with the thing he should act on first.

## Constraints

- Allowed writes: the two report files, `lesson_supersede` within Step 4's rules, the review worktree and its branch,
  and the test server that `tests/run.sh` starts. Nothing else.
- Never edit `~/.claude/lessons-mem0` directly, `CLAUDE.md`, settings, or the live Docker stack; never deploy or merge.
- Do not run `claude` or any nested Claude CLI invocation, and do not set `CLAUDE_CONFIG_DIR`.
- Do not read credentials, keys, tokens or `.env` values into the output. If a report line would contain one, say it
  was redacted.
- No cloud CLI (gcloud, gsutil, bq, firebase): this run checks against local repos and logs only.
