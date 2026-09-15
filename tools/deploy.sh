#!/bin/bash
# Rebuild the live lessons server only if the test suite passes, then wait for /health.
# On 2026-09-10 a rebuild with a syntax error in server.py put the container in a crash loop for ~80s while every
# live session's hooks were calling it. Always deploy through this, never `docker compose up --build` directly.
set -euo pipefail
# Hold the test server for the tests AND the rebuild: two deploys at once would test each other's code.
source "$(dirname "$0")/hold.sh"
hold test-server "deploy from $(git -C "$(dirname "$0")" branch --show-current 2>/dev/null) in $(cd "$(dirname "$0")/.." && pwd)" "$@"
cd "$(dirname "$0")/.."
# The full suite first, against the test server built from this same code. --quick skips the slow stages for an
# urgent fix, never the compile and unit checks.
if [ "${1:-}" = "--quick" ]; then tests/run.sh fast; else tests/run.sh; fi || { echo "NOT DEPLOYED: tests failed"; exit 1; }
python3 -m py_compile server.py selector.py events.py locks.py presence.py pathkey.py resources.py
docker compose up -d --build lessons >/dev/null 2>&1
for i in $(seq 1 45); do
  if curl -sf -m 2 localhost:8765/health >/dev/null; then echo "deployed: healthy after ${i}s"; exit 0; fi
  sleep 1
done
echo "NOT HEALTHY after 45s; last container log lines:"; docker logs --tail 20 lessons-mem0_lessons_1 2>&1 | grep -v httpx
exit 1
