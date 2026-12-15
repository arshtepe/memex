# Refactor and security plan (2026-12-15)

Branch `refactor/core-addons`, worktree `~/.memex/memex-refactor`. The live checkout `~/.memex/memex` stays on
`main` until each step has passed `tests/run.sh` there. Hard constraint: the machines already in use keep working
exactly as today. Only a setup from zero gets the new defaults.

## Steps 1 and 2: memex is memory only; loom is the entry point (done on this branch)

Decided 2026-12-15 after two other shapes (add-ons inside memex, then an add-ons repo memex loads): agents talk to the
loom (arshtepe/loom, ~/.loom; first called the orchestrator), which runs memex's memory hooks (hooks/manifest.json),
forwards the memory MCP tools, and owns session coordination, shared resources, the jobs board, the tools that came
with them, and the Codex / Copilot adapters. Memex knows nothing about it. Its docs/MIGRATION.md moves a machine over;
memories are rewritten in place once for the moved tool paths (migrations.py). Coordination between machines over the
LAN (device paths) is dropped: each machine coordinates its own sessions.

## Step 3: security fixes (from the 2026-12-15 review; ranked)

1. High. Stored CHECK commands run through `bash -lc` in tools/volatile_sweep.py with a prefix allowlist that passes
   `python3 -c ...`, `&&`, pipes and `$()`. A memory written by an injected agent or a sync peer runs on the host at
   the next daily review. Fix: argv only (shlex, no shell), reject shell metacharacters, drop `python3 -c`, `node -e`
   and `security dump-keychain` from the allowlist.
2. Not changed (decided 2026-12-15: keep it simple). A session can still record a global preference that every
   later session receives; that is how corrections become rules. Peers are covered by item 5.
3. Medium. Sync port 8767 could listen on 0.0.0.0 (LAN too, not just Tailscale). Fix: `LESSONS_LAN_BIND` set
   to the Tailscale address; install_gate refuses 0.0.0.0.
4. Medium. Unauthenticated callers can lock every peer out of sync (all remote clients look like the Docker gateway
   to the failure counter, and clock skew counts as a failure) and can send unbounded bodies to /sync/ops. Fix: cap
   the body before reading, count failures per peer node, not per IP, and do not count clock skew.
5. Medium. A compromised peer can forge ops from a third machine, rewrite or tombstone any memory, and loop the pull
   worker with a constant `seq`. Fix: bound the pull loop and the response read; peers cannot change `verify`.
6. Low. Personal-category ops are written to sync.sqlite and forwarded before they are rejected. Fix: reject first.
7. Low. tests/run.sh leaves the two test servers (no-token mode) running. Fix: stop them when the run ends.
8. Low. Floating base image tags, unpinned transitive dependencies. Fix: pin.

## Step 4: clean code (from the structure survey)

1. server.py imports connect to Qdrant: move the store behind a lazy `store.init()`, so pure helpers test on the host.
2. Blocking calls on the event loop in `/feedback/judge`, `/health`, part of `/note` and `/prompt`: wrap in
   `asyncio.to_thread`.
3. Split server.py (3175 lines) by area with `register(mcp)` modules, the pattern sync/routes.py already uses.
4. selector.py: gather each concern's state into one object first (tests poke 34 private names), then split.
5. One `post_json` / `get_json` in hooks/server_auth.py instead of ~55 hand-rolled requests; one transcript reader
   instead of 17.
6. Settings: the ~90 `LESSONS_*` variables nothing sets become constants; the rest are read in one module.
7. Remove dead code (8 names), rename the colliding `tools/events.py` / `tools/jobs.py`, delete the untracked .bak
   files.
8. ruff config (py39 for hooks, py312 for the rest) in the static test stage; tests for the untested routes and tools.
