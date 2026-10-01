# lessons-mem0

Local, personal memory for Claude Code: what Artem wants, what broke before, what is true about each machine and
project, and what a session was in the middle of. It runs on the machine itself (Docker plus a small native gate), on
macOS and Windows; two machines can each keep a full copy and sync. Nothing leaves them.

## Start here: set it up with Claude Code

Clone the repo to `~/.claude/lessons-mem0` (Windows: `%USERPROFILE%\.claude\lessons-mem0`), open Claude Code in any
folder on that machine, and give it this prompt:

```text
Set up the lessons-mem0 memory system on this machine. Read ~/.claude/lessons-mem0/docs/SETUP.md in full first and
follow it exactly: ask me the questions in section 1 in one message and wait for my answers, then do each section in
order and run every check it lists before moving on. Never read or print secrets or .env contents, merge into my
existing Claude Code config instead of overwriting it, and ask before installing any software. Stop and tell me when a
check fails instead of working around it. Finish with the report the guide asks for.
```

The guide asks about the machine's role, a model to pick memories (local, an API, or none), Claude Code accounts,
projects and scopes, personal memories, a second machine to sync with, and whether to learn from past sessions
(section 10). Other devices on the network: [docs/other-devices.md](docs/other-devices.md). A second server that keeps
its own copy and syncs (e.g. a Mac and a PC): [docs/two-servers.md](docs/two-servers.md).

```
Claude Code (desktop + CLI)    native gate 127.0.0.1:8765 (launchd / LessonsGate task): holds calls, replays the MCP
                               handshake, repairs Docker  ──▶  container gate :8764  ──▶  docker compose (lessons-mem0)
  SessionStart   ──read──▶ /context      ┌────────────────────────────────────────┐
  UserPromptSubmit ──────▶ /prompt       │ lessons  :8765   /mcp /context         │
  PreCompact ────write───▶ /note         │                  /prompt /note /health │
  SessionEnd ────write───▶ /note         │   mcp 2.1.1 + mem0ai 2.0.20            │
  Stop ── done-report nag (local)        │      │ embeddings      │ vectors       │
  MCP tools ─────────────▶ /mcp          │ ollama :11434      qdrant :6333        │
                                         └────────────────────────────────────────┘
  tools/recent_sessions.py reads ~/.claude/projects/*.jsonl directly (no writes, no model)
  tools/mine_episodes.py + tools/propose.py: past sessions' corrections -> proposed memories (SETUP.md section 10)
  selector model (picks memories per prompt): LM Studio or an API; while it is down, the memory-picker subagent
  (Sonnet 5.5) picks from the index. The container's ollama serves embeddings only.
```

## Layout

| path | what |
|---|---|
| `server.py` | MCP server, taxonomy, scopes, provenance, evolution, HTTP routes for hooks |
| `sync/` | replication between servers, store-agnostic: operation log and merge (`engine`), pairing and signed pinned HTTPS (`transport`), `worker`, `routes` |
| `memory_sync.py` | the memory store's side of sync: field merge rules, the recording wrapper, writing peers' changes into Qdrant (`tools/pair.py` pairs) |
| `hooks/` | `session_start` · `user_prompt` · `write_handoff` (PreCompact + SessionEnd) · `stop_check` · shared `scopes.py`, `patterns.py` |
| `gate/gate.py` | the front door on 8765 (native) and 8764 (container): hold, MCP handshake copy, Docker recovery; installed by `tools/install_gate.py` |
| `agents/memory-picker.md` | the fallback picker subagent, installed into every config dir by `tools/picker_agent.py` at session start |
| `tools/` | `install_gate.py` · `deploy.sh` · `pair.py` · `recent_sessions.py` · `mine_episodes.py` · `propose.py` · `import_memories.py` · `volatile_sweep.py` · `memory_hygiene.py` |
| `docker-compose.yml` | qdrant v1.19.1 · ollama 0.33.3 (nomic-embed-text) · lessons (python 3.12) |
| `~/.claude/CLAUDE.md` | the two rules memory cannot enforce: cite your source, say what actually ran |

## Kinds

| kind | what | at session start |
|---|---|---|
| `note` | short-term: constraints in force, decisions, artifacts, next step. Expires (default 3 days) | first, newest first, cap 8 |
| `preference` | how Artem wants me to work | always, cap 15 |
| `lesson` | something broke, falsifiable rule | by scope, confidence ≥ 0.30, cap 10 |
| `fact` | environment or project truth when written; carries a `verify` command | by scope, cap 10; flagged after 30d unconfirmed, not delivered after 60d, retired at 90d |
| `procedure` | non-obvious steps that worked | recall only |
| `reference` | pointer to a skill, path or URL, and when to reach for it | recall only |

## Scopes

Layered: `global` < `org:<name>` < `repo:<name>` (a folder with no git repo gets `dir:<folder>` in that place). Each memory has exactly one; a session sees global
plus its own org and repo. Derived from the path (`~/Projects/speechify/**` → `org:speechify`,
`~/Projects/wywallet-full/**` → `org:wywallet`, else `org:side-projects`). A prompt that names another repo
pulls that scope in at prompt time, because desktop sessions routinely run in one folder while the work
is in another.

## How a memory can stop being true (`ages`)

Kind says what a memory is; `ages` says what could make it false. A session sets it when recording; the kind supplies a
default (right about two thirds of the time, measured on 25 unseen memories), and a record without it gets a nudge back.

| class | what could falsify it | re-checked after |
|---|---|---|
| `durable` | nothing but Artem changing his mind: a practice, a rule, a preference | never |
| `source-bound` | some code, config or tool version moving: true while that stays put | 45d |
| `snapshot` | time alone: where a thing lives now, what is pending, which model is best | 14d |
| `historical` | nothing: a measurement from a date. Still true, may no longer be relevant | never |

The test is counterfactual, not grammatical: a rule that names the command to run is still `durable`, because the rule
is about what you should do; a memory about what that command *does* is `source-bound`. `breaks_when` says in words what
would falsify it. Past its window a memory still comes back, carrying "unconfirmed for Nd: re-check before relying on
it" where it is read; `tools/volatile_sweep.py` runs those memories' CHECK lines in each one's own repo, and the daily
review supersedes what actually failed.

## Provenance

Every durable memory says where it came from: `verified:<doc URL or command>`, `observed`, or
`inferred`. `inferred` is shown as such and can only become verified through `lesson_feedback` with a
`source`. Lessons born from a correction also carry `wrong_prior`: the claim that was wrong. That field
exists because the most expensive failure in the transcripts was a past session's inference, written
into a code comment, re-derived and defended by the next session.

## Evolution

Confidence starts at 0.50. `helped` +0.15, `confirmed` +0.10, `contradicted` −0.30, `noise` −0.20.
Auto-retires at ≤ 0.15, or after two contradictions outnumbering helps. Only ≥ 0.30 is injected.
A same-scope near-duplicate (≥ 0.94) is refused at write time and returned instead; anything from 0.80 is written and
shown in full in the save reply, so the writer updates a memory the new one contradicts. Notes expire on their own;
`lesson_promote` turns one that kept mattering into a fact or lesson. Miner output lands as `proposed`
and is never recalled until `lesson_approve`.

## Tools

`lessons_recall` · `lesson_record` · `note_record` · `lesson_promote` · `lesson_feedback` ·
`lesson_supersede` · `lessons_list` · `lessons_proposed` · `lesson_approve` · `lesson_reject` ·
`lessons_review`

Slash commands: `/lesson` (durable), `/note` (short-term).

## Run

```bash
cd ~/.claude/lessons-mem0
docker compose up -d --build          # first run pulls images and the embedding model (~1 GB)
python3 tools/install_gate.py         # native gate on 8765, container gate moves to 8764, Docker starts at login
curl -s localhost:8765/health
curl -sG localhost:8765/context --data-urlencode scope=repo:mobile-app,org:wywallet
docker compose logs -f lessons
tools/deploy.sh                       # later changes: full test suite, then rebuild and restart
docker compose down                   # add -v to wipe everything
```

Qdrant dashboard: http://localhost:6333/dashboard

## Tuning (server.py)

`START_CONF`, `DELTA`, `RETIRE_BELOW`, `INJECT_MIN_CONF`, `STALE_DAYS`, `NOTE_TTL_DAYS`,
`DUPLICATE_SCORE` (0.94), `NEAR_SCORE` (0.80), `RECALL_MIN_SCORE` (0.55), `RECALL_MAX_GAP` (0.10),
per-kind caps in `KINDS`, and the rank formula in `do_recall`. Hook triggers: `patterns.py`.
Rebuild with `docker compose up -d --build lessons`; hooks are plain files, no restart needed.

## Notes

- `cryptography` is pinned to 46.0.3: 47+ exits 132 (SIGILL) in Docker Desktop 20.10's arm64 VM.
- Docker Desktop has 2 GB RAM; the stack idles around 1 GB. Raise it before enabling `infer=True`.
- Auto-written notes are redacted server-side (JWTs, `*_API_KEY=`, `password for …`, long base64).
- BM25 hybrid search and spaCy lemmatisation are uninstalled mem0 extras; recall is pure semantic.
- The offline jobs (mine, note summarising, consolidation) talk to LM Studio at :1234 via
  `tools/local_llm.py`. A 3B-active MoE beats a 27B dense badly on a base M4: memory bandwidth,
  not compute, sets decode speed. Ollama's `27b-mlx` tag reports `nvfp4` quantization, which has
  no native Apple Silicon path.
- Embeddings still come from the container's ollama (nomic-embed-text, 274MB). LM Studio has the
  same embedding model, so that can move later; it would mean re-embedding every memory.
- The zero-dependency SQLite predecessor is still at `~/.claude/lessons-mcp/`.
