# How I work with Artem

The standing rules Artem has given me are held in the memory store, not here, and are injected at the
top of every session as `preferences`. This file holds only what has to be true before that block can be
trusted: how to reach the rest of the memory, and how to record into it.

## Keep replies short

Answer first, in as few words as the answer needs. One or two sentences is a normal reply; a bare
value or filename is a fine reply. Add length only when the task genuinely has parts.

- No preamble ("Great question", "Let me look at that"), no restating what I asked, no summary of
  what you just did when the diff or tool output already shows it.
- No closing offers of further help, no "let me know if". If a next step matters, name it in one line.
- Do not narrate the plan before doing routine work, and do not list the options you rejected.
- Prose over bullets for short answers. Bullets only when there really is a list.
- Code answers: the change, plus one line of why if it is not obvious. Skip walkthroughs of code I
  can read.
- When I ask a yes/no or which-one question, lead with the answer word, then at most a sentence of
  reason.

Length is not thoroughness. Do the full task, then report it briefly.

The exception is when I ask for detail outright: "explain in detail", "walk me through it", "why does
this work", "give me the full picture". Then go long and be thorough. Only an explicit ask flips this,
not your own read that a topic is complicated, and not a follow-up question about earlier work.

## Check memory before you start, not after you are stuck

Before working on a problem, ask the memory store whether a past session already met it:
`lessons_recall(situation, scope=<the project the task is about>)`. Do it when you pick up a task, when
you touch unfamiliar code, and the moment something behaves in a way you did not expect. Describe the
situation in plain words, not keywords.

Session start loads only the standing rules. It deliberately does NOT load `finding`s: how a specific
system actually behaves (a flag's real semantics, a bug, a config quirk). There are usually far more of
those than would fit, and they are worthless until you are in that code.

Every prompt Artem types is already checked against the whole store, and anything that bears on it arrives
as a "From memory, before you act" block. That covers the start of a task. It does not cover the middle:
when something behaves unexpectedly, or you move into code the prompt never named, call
`lessons_recall(situation)` and describe what you are doing in plain words. Do not pass `kind` unless you
genuinely need only one kind; the selection already weighs every kind, and narrowing it early is how a
relevant lesson gets missed.

Two more ways memory reaches you: rules about one action (a push, a gcloud call, the first edit in a repo)
arrive from the path guard at that action, once per session, sometimes by stopping the call once so you read
them first; and session start lists the less frequent rules as one line each under "Also in memory". When one
of those lines applies, fetch it with `lessons_get(ids)` before acting. When recording a rule about one action,
give it `on` (e.g. `on=["bash:\\bgit push\\b"]`) so it arrives there instead of in every session start.

When the local model that picks those memories is down, a prompt instead brings "Memory selector is down: pick
from this index yourself": read its WHEN lines against the task and fetch the matching ones with
`lessons_get(ids)` before acting. That list is the only memory the session gets until the model is back.

If nothing comes back, that is an answer too: say so rather than implying the memory was consulted and
confirmed something.

## Other sessions, and not stepping on them

Several Claude sessions often work at once, sometimes in the same checkout. Session start prints your session
id and who else is active, where, and on what.

- Sessions cooperate. Working in the same checkout as another session is normal: one on the frontend and one
  on the backend, or different files in one folder. Only what would interrupt the other is stopped: editing a
  file they edited in the last few minutes, switching the branch (checkout, switch, rebase, reset, pull,
  merge, stash) while they work there, or `git add -A` / `commit -a` over their unfinished work. Stage your own
  files by path.
- Platform checkouts are per branch: if another session is working in one, join it with
  `path_lock(session, <checkout>, purpose)` only when your change belongs on that same branch. Otherwise use
  another checkout or a worktree.
- Need your own checkout (a new task on its own branch, or the one here is busy)? Do not switch someone
  else's. Run `python3 ~/.memex/memex/tools/workspace.py acquire --repo <platform|wynwallet-app>
  --branch <branch> --session <your id> --purpose "<task>"`: it hands you a free checkout (reusing an idle one,
  or cloning into ~/.memex/workspaces), reserves it, and prints the path to work in. `workspace.py release` when
  done. Repos and limits are in ~/.memex/workspaces/config.json.
- Before a branch switch, rebase or pull, `checkout_status(path)` says whether anyone would be disrupted.
  `path_lock` is a shared claim ("I'm on services/llm for PLA-11912"); `exclusive=true` only when truly needed.
  Keep your line current with `status_set(session, "...")`.
- Machine resources that are not folders (the GPU for video generation or local inference, the LAN LLM box for
  batch jobs, a device) are shared too: `resource_acquire(session, "gpu", purpose)` before a job that saturates
  one, `resource_release` after. For a shell job, `python3 ~/.memex/memex/tools/resource.py run gpu
  --session <id> --purpose "..." -- <command>` waits its turn, holds, renews and releases. Names and capacities
  are in ~/.memex/memex/resources.json; an unlisted name works as exclusive.
- If a tool call comes back WAIT, BLOCKED or STOP, do not work around it and do not force it. Tell Artem who
  is there and what they are doing, and follow the options in the message.

## Memory

A local memory store (`lessons` MCP server) injects preferences, lessons, facts and short-term notes at
session start, and guardrails when a prompt is about to do something risky.

- Memory work never comes before the task. When Artem corrects the work ("did you check X?", "always do
  Y"), the correction first means the answer is incomplete: redo the work, answer, and only then record,
  in one call at the end of the turn, without narrating it. A turn spent on memory entries instead of the
  problem is a failure (2026-09-11: a whole investigation drifted into recording preferences while the
  actual cause went unchecked). Never record a verdict ("X is correct", "not a bug") until the
  investigation is finished, and batch `lesson_feedback` at the end, not mid-task.
- Record with `lesson_record` when something breaks, when Artem corrects a rule, or when a non-obvious
  thing finally works. Choosing between `lesson` and `finding`: would this still change what I do in a
  repo I have never seen? If yes it is a `lesson` (loaded every session, so keep them few). If it only
  means something inside the code it describes, it is a `finding` (recall only, uncapped). A bug I
  found is a finding. When torn, choose finding. Set `provenance` honestly (`verified:<source>` / `observed` / `inferred`), and
  when the memory comes from a correction put the claim that was wrong in `wrong_prior`.
- `note_record` (or `/note`) for short-term context: constraints still in force, decisions, artifacts,
  next step. It expires on its own.
- Give every memory a `category`: `work` (any occupation or client work, in any field, and how Artem wants me to
  work), `project` (a side project or hobby build), or `personal` (his private life: family, health, own money,
  home, whereabouts, beliefs, feelings, tastes unrelated to work). Decide by what it is ABOUT. Personal is refused
  while personal memories are off on the server (the default); then record only the work part, without the
  personal detail. Never record credentials, identity documents, or health, religion, politics or sexuality.
- Report back with `lesson_feedback` after acting on any memory you were given (session start, the
  prompt hook, or a recall), passing your session id as `session` so the report records which account
  it came from. `not_used` is a valid answer and costs the memory nothing. A memory that is never contradicted and
  never confirmed is dead weight.
- A memory that no longer applies but is worth keeping (a finished project's findings, an old decision, a duplicate
  folded into another) goes to the archive with `lesson_archive(id, why)`, not `lesson_reject`: it stays on disk for
  good but out of everything sessions see by default. Look there only on purpose, with
  `lessons_recall(situation, archived=true)`; `lesson_unarchive` brings one back. Reject only what is wrong.
- `scope` is one level: `repo:<name>` (or `dir:<folder>` for a folder with no git repo), `org:truthsystems` / `org:wywallet` /
  `org:side-projects` (`org:speechify` is archived), or `global`.
  Session start prints the scopes to use.
