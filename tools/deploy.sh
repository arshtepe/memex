#!/bin/bash
# Rebuild the live lessons server only if the test suite passes, then wait for /health.
# On 2026-09-10 a rebuild with a syntax error in server.py put the container in a crash loop for ~80s while every
# live session's hooks were calling it. Always deploy through this, never `docker compose up --build` directly.
set -euo pipefail
# Hold the test server for the tests AND the rebuild: two deploys at once would test each other's code.
source "$(dirname "$0")/hold.sh"
hold test-server "deploy from $(git -C "$(dirname "$0")" branch --show-current 2>/dev/null) in $(cd "$(dirname "$0")/.." && pwd)" "$@"
cd "$(dirname "$0")/.."
# Host python for everything but the hooks: a modern one. Bare python3 is not that everywhere: on 2026-10-12 a
# Homebrew upgrade dropped the unversioned python3 link, python3 fell through to macOS 3.9 and the unit stage failed.
PY="${LESSONS_PY:-$(for p in python3.14 python3.13 python3.12 python3; do command -v "$p" >/dev/null && { echo "$p"; break; }; done)}"
# The full suite first, against the test server built from this same code. --quick skips the slow stages for an
# urgent fix, never the compile and unit checks.
if [ "${1:-}" = "--quick" ]; then tests/run.sh fast; else tests/run.sh; fi || { echo "NOT DEPLOYED: tests failed"; exit 1; }
"$PY" -m py_compile server.py selector.py events.py diag.py embedfmt.py redaction.py migrations.py presence.py pathkey.py
# The memory-picker agent (the outage fallback spawns it) lives in the user's agents dir, not in the image.
# With the index snapshot inside it (tools/picker_agent.py), so picker spawns share the prompt cache.
"$PY" tools/picker_agent.py

# Only restart the container when something INSIDE the image changed. Hooks run from the working tree, so a
# hooks-only change is live the moment it is merged and needs no restart at all. This matters because restarting
# breaks every session that already holds an MCP connection to this server: on 2026-09-18 the 23:06 restart left a
# live desktop session unable to call lesson_feedback ("the lessons MCP server is refusing connections"), while
# sessions started afterwards were fine. The only change that day was in hooks/.
IMAGE_FILES="server.py selector.py events.py diag.py embedfmt.py redaction.py migrations.py presence.py pathkey.py auth.py memory_sync.py config/scopes.example.json \
requirements.txt Dockerfile sync"
STAMP=".last_image_sha"                      # written after each real rebuild; labels cannot be set after creation
RUNNING_SHA=$(cat "$STAMP" 2>/dev/null || true)
HEAD_SHA=$(git rev-parse HEAD 2>/dev/null || echo unknown)
if [ -n "$RUNNING_SHA" ] && [ "$HEAD_SHA" != "unknown" ] && git cat-file -e "$RUNNING_SHA^{commit}" 2>/dev/null && \
   git diff --quiet "$RUNNING_SHA" "$HEAD_SHA" -- $IMAGE_FILES 2>/dev/null && \
   curl -sf -m 2 localhost:8765/health >/dev/null 2>&1; then
  echo "no image change since ${RUNNING_SHA:0:7} and the server is healthy: hooks are already live, nothing restarted"
  exit 0
fi
docker compose up -d --build lessons >/dev/null 2>&1
# The gate (gate/gate.py) owns 8765 and holds callers while `lessons` is being replaced, so a restart no longer
# leaves sessions with a refused connection. It is a stock image with the script mounted, never rebuilt, and
# `up -d gate` is a no-op while it is already running; it is only ever created once, after the first `lessons`
# without a published 8765, because both cannot hold the port at the same time.
docker compose up -d gate >/dev/null 2>&1
echo "$HEAD_SHA" > "$STAMP"
for i in $(seq 1 45); do
  if curl -sf -m 2 localhost:8765/health >/dev/null; then
    echo "deployed: healthy after ${i}s"
    # The new server cuts the picker's index snapshot on /context; install the agent from it now, not at the next
    # session start.
    # the token goes in on stdin, never on the command line where ps would show it
    printf 'Authorization: Bearer %s' "$(cat ~/.memex/token 2>/dev/null)" | \
      curl -sf -m 10 -H @- "localhost:8765/context?scope=global&hook=deploy" >/dev/null 2>&1 || true
    echo "picker agent: $("$PY" tools/picker_agent.py)"
    exit 0
  fi
  sleep 1
done
echo "NOT HEALTHY after 45s; last container log lines:"; docker logs --tail 20 "$(docker compose ps -q lessons)" 2>&1 | grep -v httpx
exit 1
