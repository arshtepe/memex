#!/bin/bash
# Rebuild the lessons server only if the code compiles and the host-side tests pass, then wait for /health.
# On 2026-09-10 a rebuild with a syntax error in server.py put the container in a crash loop for ~80s while every
# live session's hooks were calling it. Always deploy through this, never `docker compose up --build` directly.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m py_compile server.py selector.py events.py locks.py presence.py pathkey.py
for f in hooks/*.py; do /usr/bin/python3 -m py_compile "$f"; done
docker compose up -d --build lessons >/dev/null 2>&1
for i in $(seq 1 45); do
  if curl -sf -m 2 localhost:8765/health >/dev/null; then echo "deployed: healthy after ${i}s"; exit 0; fi
  sleep 1
done
echo "NOT HEALTHY after 45s; last container log lines:"; docker logs --tail 20 lessons-mem0_lessons_1 2>&1 | grep -v httpx
exit 1
