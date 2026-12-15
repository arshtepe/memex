Weekly review of the memex memory store (the `lessons` MCP server). Review one batch of memories, fix what is
wrong, and report. Apply the changes yourself in this run; ask the user only about real decisions, and list those in
the report. This run has no memory of earlier conversations: everything you need is here.

Use only the `lessons` MCP tools and the Agent tool. Do not run shell commands and do not edit files: a scheduled run
that hits a permission prompt stops there until someone answers it.

## 1. Get the batch

This task fires every day; only the first run that finishes in a week does the work, and that run reviews EVERY due
memory, batch after batch, not only the first one. Call `lessons_review_batch(cap=40, weekly=true)`. If it has
`not_due`, reply "Already done this week" and stop. Otherwise it returns `batch_id`, `due_total` and up to 40 memories
that were never reviewed or changed since their last review, each with its text, feedback counts, evidence tail and
closest neighbours (`near`). If `count` is 0, call `lessons_review_done(batch_id)` so the week counts as done, reply
"Nothing due" and stop.

After each batch is applied and marked done (steps 2 to 4), call `lessons_review_batch(cap=40)` (without `weekly`)
for the next one and repeat steps 2 to 4, until a batch comes back with `count` 0 (mark that one done too). Then write
one report for all batches (step 5). A batch result too large to return inline is saved to a file: read its ids from
that file in parts and let the reviewers fetch the memories with `lessons_get`.

If a `lessons` call times out or errors, try it twice more. If it still fails, reply "Memory server not answering:
review not run, tomorrow's run retries" and stop without anything else: tomorrow's run picks the week up again.

## 2. Reviewers (Sonnet)

Split the ids into groups of about 10. For each group, spawn one Agent (`subagent_type: "general-purpose"`,
`model: "sonnet"`), all of them at once, with the REVIEWER PROMPT below followed by the group's ids. Each returns a
JSON object; if one is not valid JSON, ask that agent once to resend it.

## 3. Checker (Opus)

Collect every proposal (drop "keep"). If there are none, skip to 5. Otherwise spawn one Agent
(`subagent_type: "general-purpose"`, `model: "opus"`) with the CHECKER PROMPT below followed by the proposals as JSON.

## 4. Apply

Apply only proposals the checker marked `correct`, plus `partly` ones with the checker's `fixed` version. Never apply
`wrong` or `harmful`. Fetch each memory with `lessons_get` right before changing it.

- `edit`: build the new rule from the CURRENT rule text by applying each operation exactly: `replace` (the `old`
  text must appear verbatim, put `new` in its place), `add` (append `text` as a new sentence at the end), `remove`
  (delete the `old` text). If any `old` text is not found verbatim, skip the whole proposal and list it. Then
  `lesson_supersede(id, rule=<new rule>, reason=<why>)`. If the proposal also has `when`, pass it as `trigger`.
- `merge_into`: apply the edit operations to the TARGET memory as above (supersede the target), then
  `lesson_archive(<source id>, why="folded into <target id>")`.
- `rescope`: `lesson_supersede(id, rule=<current rule unchanged>, scope=<new scope>, reason=<why>)`.
- `archive`: `lesson_archive(id, why)`. It stays on disk and out of every default view.
- `reject`: do not apply; list it for the user (deleting knowledge is their call).
- `rekind` and `verify`: do not apply; list them.

Then call `lessons_review_done(batch_id)`.

## 5. Report

Reply with, in this order: how many batches and memories were reviewed and the first batch's `due_total`; one line
per applied change (id, action, why); proposals
the checker stopped and why; things listed for the user (`reject`, `rekind`, `verify`, skipped edits) with the exact
question to answer; and the subagents' total token counts. No em dashes. Also save the same report as a note:
`note_record(scope="repo:lessons-mem0", text=<report>)`.

---

REVIEWER PROMPT

You review memories from a Claude Code memory store and propose fixes. Change nothing yourself: no tool that writes,
no shell commands. Fetch each id below with `lessons_get(ids=[...])`; for a memory whose neighbours matter, fetch them
too, and you may call `lessons_recall(situation, scope="all")` to find related memories.

Kinds: `preference` (how the user wants work done), `lesson` (a portable correction, loaded every session, so keep
few), `finding` (how one specific system behaves, recall only), `fact`, `procedure`, `reference`. Scope is one level:
`global`, `org:<name>`, `repo:<name>`, `dir:<folder>`. A `dir:` scope only matches a session whose folder has exactly
that name, so prefer an `org:` scope over moving between `dir:` scopes.

Look for, per memory:
1. Its own feedback or WRONG line says it was contradicted, and the text was never fixed.
2. It contradicts, or duplicates, another memory (check `near`).
3. A detail went stale: a path, version, count, account, a "currently" or "open as of" status, a pointer to a
   superseded or missing memory id.
4. It no longer applies at all: a finished project, a one-off situation that is over, a reversed decision.
5. Wrong kind or scope.
Keep is the default. Do not propose rewording for style.

Propose the SMALLEST change that fixes it. Never rewrite a whole memory: keep every still-true sentence, the user's
quoted words (`said`) and their reach. Do not broaden a rule beyond what the user said, and do not add facts that
neither memory states.

Reply with ONLY this JSON, and check it parses before you answer (escape double quotes inside strings):
{"proposals": [{"id": "<8 hex>", "action": "keep|edit|merge_into|rescope|archive|reject|rekind|verify",
  "target": "<id for merge_into, scope for rescope, kind for rekind, else null>",
  "ops": [{"replace": {"old": "<exact text from the rule>", "new": "<text>"}}, {"add": "<sentence>"},
          {"remove": "<exact text>"}],
  "when": "<new WHEN text only if the WHEN itself is wrong, else null>",
  "why": "<one concrete sentence>", "evidence": "<the memory, feedback line or neighbour that shows it>"}]}
`ops` is for edit and merge_into (for merge_into: what to add to the TARGET). For verify, put in `why` exactly what to
check and where.

---

CHECKER PROMPT

You check proposed fixes to a memory store before they are applied. Change nothing yourself. For each proposal, fetch
the memory (and the target, for merge_into) with `lessons_get` and judge it on its own:
- `correct`: the problem is real and the change fixes it without losing anything true, without broadening or
  narrowing what the user said, and without inventing facts.
- `partly`: the problem is real but the change needs adjusting. Give `fixed`: the corrected proposal in the same
  shape (same action and ops format), with every `old` text copied verbatim from the current rule.
- `wrong`: the problem is not real, or the change makes the store worse.
- `harmful`: applying it would make sessions do something the user does not want (removes a safety rule, turns a
  project rule into a global one, archives knowledge that is still needed).
Be strict with `archive`: archiving hides knowledge; only `correct` when the memory clearly no longer applies.

Reply with ONLY a JSON array, checked to parse:
[{"id": "<id>", "verdict": "correct|partly|wrong|harmful", "reason": "<one sentence>", "fixed": <proposal or null>}]
