# Setting up memex from scratch (instructions for an LLM agent)

You are a Claude Code session asked to install this memory system on a machine. Read this whole file first, ask the
questions in section 1, then do sections 2 to 11 in order (the optional ones only when the answers say so). Verify each step before the next one: every step ends with a
check you must actually run. Stop and tell the user when a check fails; do not work around it.

Ground rules while you do this:
- Never read a secret into the conversation. The LM Studio key and device tokens go into files the user fills, or
  files a tool writes; you only ever handle their paths. If the user pastes a secret, save it straight to the file it
  belongs in (chmod 600) and stop repeating it.
- Merge into the user's existing Claude Code config (`settings.json`, `CLAUDE.md`, `.claude.json`); never overwrite.
  Back each file up first (`cp file file.bak.$(date +%s)`).
- The repo must live at `~/.memex/memex`. Hooks, CLAUDE.md and several defaults use that path.

## What you are installing

- A Docker stack: Qdrant (vector store, `127.0.0.1:6333`, every call needs `QDRANT_API_KEY` from `.env`), Ollama
  (embeddings only, `nomic-embed-text`), and the `lessons` server: MCP at `/mcp` plus the HTTP routes the hooks call.
  Every call needs a token. Port 8765 is loopback-only and takes this machine's token, `~/.memex/token` (readable
  only by the user; the hooks, the tools and Claude Code's MCP connection send it). Port 8767 syncs with a second
  server over HTTPS with signed requests, paired by a one-time code (`docs/two-servers.md`); it stays on loopback
  until opened on purpose. Port 8766 (plain HTTP, per-device token) is only for a device without its own server and
  is not published unless you add it (`docs/other-devices.md`).
- Claude Code hooks (`hooks/`): session start block, per-prompt memory selection, the path guard (coordination
  between sessions and memories delivered at their action), Stop checks, handoff notes on session end.
- A native gate on `127.0.0.1:8765` (*host*), installed by `tools/install_gate.py`: `gate/gate.py` run outside Docker
  (launchd on macOS, the `LessonsGate` logon task on Windows), forwarding to the container gate on `127.0.0.1:8764`.
  It answers before Docker is up, holds calls while the server restarts instead of refusing them, replays the MCP
  handshake from a saved copy so a session that connects during an outage keeps its tools, and repairs Docker under
  it: after 3 minutes of failed `/health` it starts Docker Desktop, runs `docker compose up -d`, or recreates the
  `gate` and `lessons` containers, whichever applies (`logs/gate-native.log`, `logs/gate-recovery.json`).
- An optional model that picks which memories fit each prompt (the "selector": LM Studio, another local server, or an
  API). Without it everything still works: each prompt gets the closest memories by embedding, and the session is
  asked to spawn the `memory-picker` subagent (Sonnet 5.5, `agents/memory-picker.md`), which reads the memory index
  and returns the ids that apply. Session start installs that agent into every Claude Code config dir by itself
  (`tools/picker_agent.py`).

Two roles: a HOST runs the Docker stack; a CLIENT device only has the repo (hooks and tools) and talks to a host over
the LAN. Two hosts can also sync with each other, each keeping a full copy (`docs/two-servers.md`). Sections marked *(host)* or *(client)* apply to one role only.

## 1. Ask the user first

**Started by loom's setup?** Loom (`~/.loom/docs/SETUP.md`) asks the user these same questions A to H before it
installs memex, and hands you the answers. Then do not ask again: take its answers, treat decision 8 (loom) as yes,
and go straight to section 2. Everything below about deciding things yourself still applies.

The user is not expected to know any of the technical parts, and is not asked about them. Decide and set up all of
it yourself, with the defaults in this guide: ports and free ports, Docker and the containers, tokens and keys,
addresses, scopes, which model picks memories and how it is reached. For answer C: with "on this computer", find a
local model server yourself (LM Studio, Ollama) and pick a model it has loaded; with "online", use Anthropic and
`claude-sonnet-5-5` (check the current id), and only ask the user to put their API key into the key file. The one
thing to ask before doing is installing software, and then in one plain sentence ("I need to install Docker
Desktop, the program that runs the memory server. OK?").

Ask only the questions below, in plain words, in one short message, and wait for the reply:

- Everyday language only: no ports, Docker, tokens, scopes, config dirs or model ids. Say "your computer", "the AI
  that picks memories", "your past Claude chats".
- One line per question, with the default in brackets, so "defaults" or "1 yes, 3 no" is a full answer.
- Do not ask what you can find out yourself. Look first, then only confirm: which Claude accounts and config dirs
  exist (5), whether hooks or a CLAUDE.md are already there (6), which projects and organisations their git remotes
  show (7, propose the mapping), whether the repo is already cloned (2). Development tooling (14) defaults to yes
  without asking; the daily review (12) stays off unless they ask for it.
- Ask a follow-up only when an answer needs one (an address, a model, an old computer to copy from), again in one
  short message.

Send roughly this, adjusted to what you already found:

> Before I set up memory for Claude, a few quick questions. Reply "defaults" to take what's in brackets.
>
> A. Should this computer keep the memory, or connect to another computer that already has it? [this one keeps it]
> B. Start fresh, or bring memories over from another computer? [fresh]
> C. Memory works better when an AI picks the right notes for each message. Use one running on this computer
>    (private, needs a strong graphics card), a paid online one (a small cost per message), or none for now? [none for now]
> D. Should it also remember personal things (family, health, money, home), or only work and projects? [only work]
> E. Is there another computer of yours that should share the same memory? [no]
> F. Can I look through your past Claude chats on this computer for times you corrected Claude, and suggest notes
>    from them? You approve each one. [yes, last 30 days]
> G. What name should Claude use for you? [your first name]
> H. Back up the memory every day to a compressed file on this computer, outside Docker, so it survives if Docker
>    breaks? [yes, keep 14 days in ~/.memex/backups]

How the replies map to the decisions below: A is 1 (and 9), B is 3, C is 4, D is 12, E is 10, F is 14, G is 6,
H is 15.
Loom (8) keeps its default (not installed) unless the user brings it up.

### What each answer decides (for you, not for the user)

1. **Role.** Is this machine the host that runs the server, or a client that connects to an existing host? If a
   client: the host's LAN address, and the device name to use (e.g. `laptop`).
2. **Where the repo comes from.** Skip this when the repo is already at `~/.memex/memex` (the README's start
   prompt clones it there before you read this file). Otherwise: usually a clone of the GitHub repo [`https://github.com/arshtepe/memex`], or a copy from the host (e.g. `rsync`/AirDrop of `~/.memex/memex`
   without `logs/ state/ secrets/ .venv/`).
3. **Existing memories.** Start empty, or migrate the store from an old host? If migrating: can the user run a
   command on the old host (to export the Qdrant volume), and should the memory owner id (`LESSONS_USER`) stay the same as on the old host [`me`]?
4. **A model to pick memories** *(host)*. Recommend yes: without one every prompt gets embedding matches only, which
   bring loosely related memories and miss ones worded differently. Then ask which kind:
   - **Local** (no data leaves the machine, no per-call cost): LM Studio, Ollama or vLLM on this machine or the LAN.
     Its address [`http://127.0.0.1:1234/v1`] and the loaded model id [`qwen3.8-27b`]. Needs a model that
     holds the whole memory index in context (about 35k tokens for ~470 memories in 2026-10, growing with the store),
     and a GPU that stays free for it: a selector that is down falls back to the picker subagent on every prompt.
   - **API** (no hardware, but every prompt sends the memory index and the task text to that provider):
     - any **OpenAI-compatible Chat Completions** API (OpenAI, OpenRouter, CoreWeave, a hosted vLLM): its base URL
       (e.g. `https://api.openai.com/v1`, `https://openrouter.ai/api/v1`, `https://api.inference.wandb.ai/v1`) and
       the model id;
     - or **Anthropic** (Messages API): the model id [`claude-sonnet-5-5`; `claude-opus-5-5` picks better and costs
       twice as much, `claude-haiku-5-5` costs far less]. Check the current ids at
       https://platform.claude.com/docs/en/models/overview before writing one down. **A Haiku model needs thinking
       on:** set `"effort"` on its entry (`--effort` in the helper). Measured 2026-12-10 on 38 live prompts:
       without thinking Haiku 5.5 answered NONE on 23 and missed a rule the prompt named; with `"effort": "low"`
       it answered NONE on 3, at about 2.7 s a prompt; with `"high"`, NONE on 4 at about 4.4 s (max 7.9 s), picking
       differently on 31 of the 38 (no ground truth said which level picks better).
   - **None** (embedding fallbacks only).

   More than one is fine, in order of preference: e.g. the local model first and an API as its fallback for when
   the local box is off. Ask for the order.

   If the choice needs an API key, ask the user to put it into `~/.memex/memex/.llm_key` themselves, or to
   tell you where the key file already is. Never ask for the key in chat.

   A model can also be kept for one **domain** only (question 7): e.g. a company's API key that should pay for that
   company's sessions and nothing else. It serves only sessions in that domain, only when the shared models cannot
   answer, and sees only that domain's memories plus global ones. Ask whether any key is meant for one domain.
5. **Claude accounts on this machine.** Which Claude Code config dirs are in use: the default (`~/.claude`,
   `~/.claude.json`) and any `CLAUDE_CONFIG_DIR=...` ones (e.g. a work account behind a shell alias)? Hooks and the
   MCP server are registered per config dir. Is `settings.json` shared between them (symlink) or separate?
6. **Existing Claude Code config.** Are there hooks in `settings.json` or rules in `~/.claude/CLAUDE.md` already?
   Merge with them [yes]. What name should `CLAUDE.md` use for the user (the shipped copy has a `<Your name>` placeholder)?
7. **Projects and scopes.** Which git remote owners or repos belong to which organisation, e.g.
   `AcmeCorp/ -> org:acme`, `myname/ -> org:side-projects`? Any repo whose scope name should differ from its
   remote name? Any folders without a git remote that still belong to an organisation?
   Should any organisation be a separate **domain** [none]: its sessions see only its own memories plus global
   ones, and other sessions do not see its memories? A domain is recognised by its orgs and/or by the email suffix
   of the Claude account the session runs under (e.g. a work account `@example.com`).
8. **Loom** [no]. The entry point agents talk to, in its own repo (arshtepe/loom): it runs these
   memory hooks and adds coordination between sessions in a shared checkout, shared machine resources (a GPU), the
   background-jobs board, PR watching, and Codex / Copilot / Antigravity support. Install it? If yes, follow its
   docs/MIGRATION.md after section 6 here.
9. **Other devices** *(host)*. Will other machines use this server over the LAN? Their names (one token each). Is
    the network trusted, or should they connect over a VPN such as Tailscale (the LAN port is plain HTTP)?
10. **A second server** *(host)*. Should this machine keep its own full copy and sync with another host (e.g. a Mac
    and a PC, each working when the other is off)? If yes, follow `docs/two-servers.md` after section 6 instead of
    making one machine a client of the other. The names for both machines and their LAN addresses. With no, leave
    sync off (the default, `LESSONS_SYNC=off`): the server then has no sync port and nothing reachable from outside
    this computer.
11. **Weekly review** [no]. A scheduled task in the Claude desktop app reviews up to 40 memories a week that are new
    or changed since their last review: Sonnet subagents propose small edits, an Opus subagent checks each one, and
    only the checked ones are applied (archive, never delete). First real run 2026-10-13: 40 memories, about 370k
    subagent tokens, 1 change applied, 3 questions for the user, no permission prompts. If yes: which account, and
    what time [10:00]? It fires daily and does the week's review on the first day it gets through.
12. **Personal memories** [no]. Besides work (any occupation, in any field) and side projects, should the memory also
    keep things about the user's private life: family, health, their own money, home and whereabouts, beliefs,
    feelings, tastes unrelated to work? With no, nothing personal is ever saved, received from a syncing server, or
    shown. Credentials, identity documents and health, religion, politics or sexuality are never stored either way.
13. **Development tooling.** Install the test suite's linter (`pyflakes` in a repo-local `.venv`) and the git
    pre-commit hook [yes]?
14. **Learn from past sessions** [yes, last 30 days]. Read this machine's Claude Code transcripts
    (`~/.claude/projects`, plus each other config dir's `projects/`) for the moments the user corrected a session, and
    turn them into proposed memories the user approves one by one (section 10)? Nothing leaves the machine except
    what the installing session itself reads; it runs on this session's account, roughly 0.5 to 1M tokens for 30
    days of history (an estimate: 30 days on one busy machine held 730 correction episodes, ~134k tokens of text).
    A shorter window costs less.
15. **Daily backups** *(host)* [yes, ~/.memex/backups, 14 days, 03:17]. The store lives in a Docker volume; if Docker's
    disk is lost or corrupted, every memory goes with it (2026-10-13: a full system drive hung Docker on one machine
    and damaged its image store). With yes, section 11 schedules `tools/backup.py` with the operating system's own
    scheduler (no Claude session, no tokens): a Qdrant snapshot per collection, gzipped into the folder, older than
    the kept days deleted, the newest always kept. Ask for a different folder only if the user names one; a second
    disk or a synced folder is better than the system drive.

## 2. Prerequisites

Check what is there; install nothing without saying what and why.

- *(host)* Docker with Compose: `docker compose version`. Ports 8764, 8765, 8766, 8767 and 6333 free on loopback:
  `lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(876[4-7]|6333) '` prints nothing (Windows:
  `netstat -ano | findstr LISTENING | findstr ":876 :6333"`).
- Python 3 on PATH as `python3` (hooks must run on Python 3.9+; macOS `/usr/bin/python3` is fine): `python3 --version`.
- git: `git --version`. Claude Code: `claude --version`.

Check: all commands above succeed.

**Windows hosts.** Everything below works on Windows with Docker Desktop (WSL2 backend) and Python 3 from python.org
(`py -3` or `python`; use it wherever this guide says `python3`). Differences that matter:
- Run commands from `%USERPROFILE%\.memex\memex` in cmd or PowerShell; `chmod 600` has no equivalent and is
  skipped. Never print `.env` to change one line in it: edit the line in a script (PowerShell `[IO.File]` read,
  regex replace, write) so secrets in the file never reach the conversation.
- The native gate starts from `tools/gate-native.cmd`, registered as the `LessonsGate` logon task by
  `tools/install_gate.py`. It runs only while the user is logged in, so Docker Desktop must start at login too (the
  installer sets that). A second task, `LessonsGateCheck`, looks every 5 minutes and starts the gate again when nothing
  listens on 8765; it writes a `check:` line to `logs/gate-native.log` when it had to.
- Over ssh (a session on another machine doing the work remotely), `docker compose build` fails on the Windows
  credential helper; build with `docker build -t lessons-mem0-lessons:latest .` instead, then `docker compose up -d
  --force-recreate lessons`. Compose on Windows names things with hyphens (`lessons-mem0-lessons-1`); on macOS it may
  use underscores.

## 3. Get the repo

Put it at `~/.memex/memex` from the source the user gave (question 2). Then:

    cd ~/.memex/memex
    git init -q 2>/dev/null; git status --short | head     # it should already be a repo; this only confirms it
    mkdir -p secrets logs state
    touch .llm_key && chmod 600 .llm_key                   # must exist: compose mounts it, empty means "no key"
    cp .env.example .env                                   # then edit LM_STUDIO_URL (section 4)

Check: `ls ~/.memex/memex/server.py ~/.memex/memex/hooks/path_guard.py` both exist.

## 4. Configure *(host)*

Edit only what the answers require.

- Model for picking memories (answer 4):
  - **One local model:** `.env` `LM_STUDIO_URL=<address>` and, in `docker-compose.yml`, `LESSONS_SELECTOR_MODEL=<model
    id>`. If the server runs on this same Mac, use `http://host.docker.internal:1234/v1` (the memory server runs in
    Docker, where 127.0.0.1 is the container). For a model on another machine, use an address that does not move:
    its Tailscale address (`tailscale status`) if both machines are on a tailnet, otherwise a DHCP reservation. A plain
    LAN address is not enough: on 2026-09-15 the router gave the model box a new one and every session ran without
    memory selection for 14 hours. Tailscale must then stay running on the host.
  - **An API, or more than one model:** copy `config/selector/models.example.json` to `config/selector/models.json`
    and list the models in order of preference; the first that is up serves, the next ones are fallbacks, and the
    server moves back up when a higher one returns (checked every 15 min). Each entry: `provider` (`openai` for any
    OpenAI-compatible Chat Completions API, with `url` its base URL; `anthropic` for the Messages API), `model`, and
    `key_file` when it needs a key. Give hosted `openai` entries `"extra_body": {}`: the default is the local Qwen
    settings, which hosted APIs reject.
  - Or with the helper instead of editing JSON: `python3 tools/selector_models.py add <name> --provider
    anthropic|openai --model <id> [--url <base url>] [--domain <domain>]`; `list` shows models, domains and which
    keys are present (never their contents). `--domain` makes the model serve only that domain (see below).
  - **Keys:** `.llm_key` for the first model, or a file per model in `secrets/` named by its `key_file`. The user
    fills each one, e.g. with `python3 tools/selector_models.py key <name>` (reads it without echo, writes it mode
    600). Do not open them. Keys never leave the device: `secrets/`, `.llm_key` and `models.json` are git-ignored,
    sync carries memories and not files, and a selection a paired server asks for never uses a domain model.
  - **None:** change nothing; the server treats the model as down and uses the fallbacks.
- `.env`: `LESSONS_PERSONAL_MEMORIES=true` only if the user said yes to question 12; otherwise leave it `false`.
- `.llm_key`: filled by the user (answer 4), or left empty when the server needs no key. Do not open it.
- `.env`: `LESSONS_USER`, the memory owner id in the store [`me`] (docker-compose reads it as `${LESSONS_USER:-me}`).
  Answer 3: when migrating, keep the old host's value, or its memories will not be found.
- `.env`, optional: `LESSONS_USER_NAME` (how the server names the user in text it shows sessions, default "the user";
  use the name from answer 6) and `LESSONS_USER_PRONOUN` (`he`, `she` or `they`, default `they`). In the shell
  profile instead, if wanted: `LESSONS_EXCLUDE_SESSIONS` (comma list of session id prefixes the analysis tools skip).
- `config/scopes.json` (copy `config/scopes.example.json`; this machine's own, not tracked): `remotes` from answer 7 (first match wins, owner prefixes like `AcmeCorp/`), `repo_aliases`
  for renamed scopes, `paths` for folders without a remote. Optional: `mentions`, a list of
  `{"match": "<regex>", "scopes": "repo:x,org:y"}` for paths or repo names a prompt can mention, which pull those
  scopes in; `project_names`, names that mark a global memory as probably project-specific in the hygiene report;
  `review_scopes`, the scopes whose start-block size the daily review tracks [`["global"]`]; `scope_dirs`, the
  folder each scope's CHECK lines run in (`{"repo:x": ["~/src/x"]}`, for tools/volatile_sweep.py).
  The shipped file is an example (`AcmeCorp`, `myname`, `globex`): replace its entries with the user's own.
  Domains from answer 7: `python3 tools/selector_models.py domain <name> --org org:<x> [--account @<company>.com]`
  (or `"domains": {"<name>": {"orgs": [...], "accounts": [...]}}` in `config/scopes.json`). Remove the example's domains. The server reads the file when it starts: restart it
  (`docker compose restart lessons`) after changing it.
Check: `python3 -c "import json;json.load(open('config/scopes.json'))"`
prints nothing, and `docker compose config --quiet` succeeds.

- `config/completion-rules.json` (optional, git-ignored; start from `config/completion-rules.example.json`, or point
  `LESSONS_COMPLETION_RULES` in the shell profile at another path): the stop gate's required-step rules and the memory ids they hang on.
  Without it those rules are off.

`.env` also gets `GATE_HOST_PORT=8764`, written by `tools/install_gate.py` in section 5; do not add it by hand.

## 5. Start the server *(host)*

    cd ~/.memex/memex
    python3 tools/install_gate.py --keys  # Qdrant's key into .env and this machine's token into ~/.memex/token
    docker compose up -d --build          # first run pulls images and the embedding model (a few hundred MB)
    for i in $(seq 1 120); do curl -sf localhost:8765/health >/dev/null && break; sleep 2; done
    curl -s localhost:8765/health

Check: `/health` returns `"ok": true`, and `"selector": {... "box_up": true}` if a local model was configured (false
with `box_reason` explaining why, when it is not reachable: fix the address or key before continuing).

Then install the native gate (it moves the container gate to 8764 and takes 8765 itself):

    python3 tools/install_gate.py          # safe to rerun; --check only reports

Check: it prints `127.0.0.1:8765 answers; container gate on 8764 answers`, and `logs/gate-native.log` ends with
`recovery on: ...` and `backend answers MCP`. It also sets `headersHelper` on the `lessons` MCP entry of every
`.claude.json` it finds (run it again after section 6 adds the entry), so the MCP connection sends the token.

Migrating memories (answer 3): on the OLD host, stop the stack and archive the Qdrant volume; on this host, restore
it into the same volume name before `docker compose up`, keeping `LESSONS_USER` identical:

    # old host
    docker compose stop && docker run --rm -v lessons-mem0_qdrant_data:/data -v "$PWD":/out alpine tar czf /out/qdrant.tgz -C /data .
    # new host, before the first `up` (or after `docker compose down`)
    docker volume create lessons-mem0_qdrant_data
    docker run --rm -v lessons-mem0_qdrant_data:/data -v "$PWD":/in alpine sh -c "cd /data && tar xzf /in/qdrant.tgz"

Check after migration: `/health` shows the old host's point count.

## 6. Wire Claude Code

Do this for EVERY config dir from answer 5.

**Hooks.** Merge the `hooks` object from `config/settings.hooks.json` into that config dir's `settings.json`: add
each entry, keep the user's own hooks, do not duplicate an entry that is already there. The commands use
`$HOME/.memex/memex/hooks/...` and `python3`. Hooks take effect in running sessions at once.

**MCP server.** Register the server at user scope, in that config dir's `.claude.json`:

    # host (and any session on the host)
    CLAUDE_CONFIG_DIR=<dir or unset> claude mcp add --transport http --scope user lessons http://127.0.0.1:8765/mcp
    python3 tools/install_gate.py           # adds the headersHelper that sends ~/.memex/token to that entry

On a *client*, edit `.claude.json` directly so no token is written into it (the helper reads the token file):

    "lessons": {"type": "http", "url": "http://<host>:8766/mcp",
                "headersHelper": "python3 $HOME/.memex/memex/tools/mcp_headers.py"}

**CLAUDE.md.** Merge `config/CLAUDE.md` into `~/.claude/CLAUDE.md` (answer 6): it explains to every session how
memory reaches it and how to record. Replace the user's name throughout. If the user keeps their own rules there,
append this file's sections instead of replacing theirs.

**Skills** *(host)*. Give every installed skill a reference memory, so memory selection can suggest it and a rule
that names a skill can require it:

    python3 tools/sync_skills.py            # dry run: what it would record, adopt, refresh or retire
    python3 tools/sync_skills.py --apply

Check: in a NEW Claude Code session, the start shows `# Memories from past sessions` and `**Your session id:`; run
`claude mcp list` (with the right `CLAUDE_CONFIG_DIR`) and see `lessons` connected. The start block is saved to a file
and only its first 2 KB shown when it is large; that is a known limit, not a failed install. Also check the hooks
merged in full: `settings.json` must hold every command in `config/settings.hooks.json` (12 entries across
SessionStart, UserPromptSubmit, PreCompact, SessionEnd, Stop, PreToolUse and PostToolUseFailure).

## 7. Client devices

*(host)*, for each device from answer 9:

    python3 tools/tokens.py create --name <device>     # prints the token ONCE on stderr/stdout; the user copies it
    # publish 8766 on a VPN address with docker-compose.override.yml, see docs/other-devices.md (plain HTTP)

Do not copy the token into the conversation or any file other than the device's token file. `tokens.py revoke --name`
cuts a device off.

*(client)*, after sections 2, 3 and 6:

    # the user puts the token here (you do not open it)
    touch ~/.memex/memex/.server_token && chmod 600 ~/.memex/memex/.server_token
    # in the shell profile Claude Code starts from
    export LESSONS_SERVER=http://<host LAN IP or VPN address>:8766

Check from the client: `curl -s -o /dev/null -w '%{http_code}' $LESSONS_SERVER/presence` prints `401` (the port is
reachable and locked), and a new Claude Code session shows the memory start block; on the host, `/presence` lists the
session as `on <device>`. Details and the threat model: `docs/other-devices.md`.

## 8. Development tooling and tests *(host)*

Only with answer 13:

    python3 -m venv .venv && .venv/bin/pip install pyflakes
    sh tools/install-git-hooks.sh          # pre-commit runs the fast test stages
    tests/run.sh                           # static, unit, server-unit, integration (5 to 8 minutes)

The pre-push hook checks that a push goes to, and authenticates as, the GitHub owner set in
`git config memex.pushOwner arshtepe` (or `MEMEX_PUSH_OWNER`). Unset, it does no owner check.

The suite starts its own test server (port 18765/18766, collection `lessons_test`, a fake LLM on 127.0.0.1:18799)
and never touches the live store. Always deploy later changes through `tools/deploy.sh`, which runs the suite first.
With loom installed, both take its `test-server` resource themselves (`tools/hold.sh`) and wait in line if
another session is running them, so keep `test-server` and `lan-llm` in its `config/resources.json` when you edit it.

Check: the last line is `ALL STAGES PASSED`.

## 9. Optional: weekly review

With answer 11, create a scheduled task in the Claude desktop app (the scheduled-tasks tool) named
`memory-weekly-review`, with the prompt from `config/memory-review.md`, scheduled DAILY at the chosen time (cron, local
time, e.g. `11 10 * * *`). The prompt asks the server whether this week's review already finished and stops if so, so
the first day of the week whose run gets through does the review: a Monday run that meets a sleeping Mac or a server
still coming back is retried the next day instead of a week later. The prompt uses only the memory tools and subagents, so it does not stop on permission prompts. Start it once with
"Run now" (or the run_scheduled_task tool) and read the run: it must end with a report and call
`lessons_review_done`.

The task keeps its own copy of the prompt; after pulling changes to `config/memory-review.md`, update the task's prompt
too.

Check: the first run's last message is the report, and `lessons_review_batch` then offers the next memories, not the
same ones.

## 10. Optional: learn from past sessions

With answer 14. This reads the user's own transcripts, so do it yourself in this session; do not hand it to a
scheduled job, `claude -p` or a script that calls a model.

1. Collect the correction episodes (no model; it only selects and formats):

       python3 tools/mine_episodes.py 30 --json [--root <other config dir>/projects ...] > /tmp/episodes.json

   Use the window from answer 14. Count them first; above ~300, ask the user whether to shorten the window.
2. Read them in batches of about 40 with Sonnet subagents (`general-purpose`, model `sonnet`), several at once. Give
   each subagent only its batch file and these rules, so nothing else leaks in:
   - one proposal per lesson the user actually taught (a correction, an "always/never", a preference), not per
     episode; skip one-off task details;
   - each proposal: `kind` (lesson, preference, finding, fact, procedure), `scope` (from `scopes.json`: the project
     the episode is about), `trigger` (the situation, so a future session can match it), `rule` (opening with the
     one-sentence instruction), `evidence` (session id and date), `said` (the user's exact words, copied), `ages`;
   - never a secret, token, password or identity document; nothing personal unless answer 12 was yes;
   - output a JSON list only.
3. Merge the batches, drop near-identical proposals, and store them as proposed:

       python3 tools/propose.py /tmp/proposals.json

   Proposed memories are never shown to a session until approved, and a duplicate of a stored memory is refused
   and listed.
4. Show the user the list (`lessons_proposed`), grouped by project, and approve only what they keep
   (`lesson_approve` / `lesson_reject`). Delete `/tmp/episodes.json` and the batch files afterwards.

Check: `lessons_proposed` is empty at the end (everything approved or rejected), and the report states how many
episodes were read, how many proposals were made, and how many the user kept.

## 11. Optional: daily backups *(host)*

With answer 15 yes:

    python3 tools/install_backup.py --enable --dir <folder> --keep <days> --time <HH:MM>

It writes the choices to `.env`, registers the daily job (launchd agent `com.lessons-mem0.backup` on macOS, Task
Scheduler task `LessonsBackup` on Windows, a crontab line on Linux) and takes the first backup at once. With no, do
nothing; the user can turn it on later with the same command, and off with `--disable` (existing backups are kept).

Restore after a disaster, once the server runs again: `python3 tools/backup.py list`, then
`python3 tools/backup.py restore <file> --yes` (it replaces that collection with the backup).

Check: `python3 tools/install_backup.py --check` prints `backups scheduled` and at least one file.

## Final report to the user

State what you ran and what each check printed, one line per section, plus anything skipped and why (for example
"no local model: sessions use the fallback index"). List the files you changed outside the repo (`settings.json`,
`.claude.json`, `CLAUDE.md`) with the backup paths.
