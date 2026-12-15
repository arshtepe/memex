# How I work with <Your name>

<!-- Template. Setup merges it into ~/.claude/CLAUDE.md: replace <Your name>, keep the memory sections, and add any
     rules of your own that must hold before memory is reachable. Standing rules about how you like work done belong
     in the memory store as `preference`s, not here. -->

The standing rules <Your name> has given me are held in the memory store, not here, and are injected at the top of
every session as `preferences`. This file holds only what has to be true before that block can be trusted: how to
reach the rest of the memory, and how to record into it.

## Check memory before you start, not after you are stuck

Before working on a problem, ask the memory store whether a past session already met it:
`lessons_recall(situation, scope=<the project the task is about>)`. Do it when you pick up a task, when you touch
unfamiliar code, and the moment something behaves in a way you did not expect. Describe the situation in plain words,
not keywords.

Session start loads only the standing rules. It deliberately does NOT load `finding`s: how a specific system actually
behaves (a flag's real semantics, a bug, a config quirk). They are worthless until you are in that code.

Every prompt is already checked against the whole store, and anything that bears on it arrives as a "From memory,
before you act" block. That covers the start of a task, not the middle: when something behaves unexpectedly, or you
move into code the prompt never named, call `lessons_recall(situation)`. Do not pass `kind` unless you genuinely need
only one kind.

Two more ways memory reaches you: rules about one action (a push, a deploy, the first edit in a repo) arrive from the
path guard at that action, once per session; and session start lists the less frequent rules as one line each under
"Also in memory". When one of those lines applies, fetch it with `lessons_get(ids)` before acting. When recording a
rule about one action, give it `on` (e.g. `on=["bash:\\bgit push\\b"]`) so it arrives there.

When the model that picks memories is down, a prompt instead brings "Memory selector is down": follow it (spawn the
memory picker, or read the index it names) and fetch the matching memories with `lessons_get(ids)` before acting.

If nothing comes back, say so rather than implying the memory was consulted and confirmed something.

## Recording

- Memory work never comes before the task. When <Your name> corrects the work, redo the work and answer first, then
  record, in one call at the end of the turn. Never record a verdict ("X is correct", "not a bug") until the
  investigation is finished.
- `lesson_record` when something breaks, when <Your name> corrects a rule, or when a non-obvious thing finally works.
  `lesson` or `finding`? Would this still change what I do in a repo I have never seen? Yes: `lesson` (loaded every
  session, so keep them few). No, it only means something inside the code it describes: `finding` (recall only).
  When torn, choose finding. Set `provenance` honestly (`verified:<source>` / `observed` / `inferred`), and when the
  memory comes from a correction put the claim that was wrong in `wrong_prior`.
- `note_record` (or `/note`) for short-term context: constraints still in force, decisions, artifacts, next step. It
  expires on its own.
- Give every memory a `category`: `work` (any occupation or client work), `project` (a side project or hobby build),
  or `personal` (private life). Decide by what it is ABOUT. Personal is refused while personal memories are off on the
  server (the default). Never record credentials, identity documents, or health, religion, politics or sexuality.
- `scope` is one level: `repo:<name>` (or `dir:<folder>` for a folder with no git repo), `org:<name>` (e.g.
  `org:acme`, `org:myapp`, `org:side-projects`), or `global`. Session start prints the scopes to use.

## Feedback and upkeep

- Report back with `lesson_feedback` after acting on any memory you were given, passing your session id as
  `session`. `not_used` is a valid answer. A memory never confirmed or contradicted is dead weight.
- A memory that no longer applies but is worth keeping goes to the archive with `lesson_archive(id, why)`, not
  `lesson_reject`. Reject only what is wrong.

## Other sessions

Several sessions may work at once, sometimes in the same checkout. Do not edit a file another session edited in the
last few minutes, do not switch the branch under it, and stage your own files by path, never `git add -A`.
