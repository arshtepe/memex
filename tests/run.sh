#!/bin/bash
# The lessons-mem0 test suite. Stages, fastest first; run with no argument for all of them.
#
#   tests/run.sh static        compile every file (hooks under /usr/bin/python3, which they run on) + pyflakes
#   tests/run.sh unit          host unit tests: modules, selector (fake LLM), hook logic under both pythons, tools
#   tests/run.sh server        server.py unit tests inside the test container (needs mem0)
#   tests/run.sh integration   API + hooks against the test server (port 18765, collection lessons_test, fake LLM)
#   tests/run.sh fast          static + unit: what pre-commit runs
#
# Nothing here touches the live server, the live store or the live logs. The test server is built from the
# current code every time it is needed, so a stale image cannot pass a test the code would fail.
set -uo pipefail
# One suite at a time on this machine: the test servers, the fake LLM port and the test collections are shared.
# Static-only runs touch none of that and skip the queue.
if [ "${*:-}" != "static" ]; then
  source "$(dirname "$0")/../tools/hold.sh"
  hold test-server "tests ${*:-all} on $(git -C "$(dirname "$0")" branch --show-current 2>/dev/null) in $(cd "$(dirname "$0")/.." && pwd)" "$@"
fi
cd "$(dirname "$0")/.."
# Host python for everything but the hooks: a modern one. Bare python3 is not that everywhere: on 2026-10-12 a
# Homebrew upgrade dropped the unversioned python3 link, python3 fell through to macOS 3.9 and the unit stage failed.
PY="${LESSONS_PY:-$(for p in python3.14 python3.13 python3.12 python3; do command -v "$p" >/dev/null && { echo "$p"; break; }; done)}"
# A review worktree (~/.memex/memex-review-*) must reuse the live stack's Qdrant and Ollama, never start a
# second stack or recreate them: same compose project, and only the test container is (re)built (--no-deps).
export COMPOSE_PROJECT_NAME=lessons-mem0
# Git exports these to hooks. Inherited by a test that runs `git init <tmp>`, GIT_DIR makes git re-initialise the
# REAL repository instead, and set core.bare=true on it: on 2026-09-14 the daily review's worktree commit ran the
# pre-commit tests and left the main checkout unable to run git status.
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_PREFIX GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
# Hooks run as subprocesses in several stages and log through hooklog, which defaults to ./logs. Point them
# somewhere throwaway so a test run never adds rows to the live logs/hooks.jsonl the daily review reads.
# The shipped example scopes, never this machine's own config/scopes.json: tests are written for the example.
export LESSONS_SCOPES_CONFIG="$(cd "$(dirname "$0")/.." && pwd)/config/scopes.example.json"
export LESSONS_HOOK_LOG_DIR="${LESSONS_HOOK_LOG_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/lessons-test-logs.XXXXXX")}"
# Same for the session-start hook installing the memory-picker agent (tools/picker_agent.py).
export LESSONS_PICKER_AGENT="${LESSONS_PICKER_AGENT:-$(mktemp -d "${TMPDIR:-/tmp}/lessons-test-agents.XXXXXX")/memory-picker.md}"
# And from the machine's own Claude login: the hooks read the account from CLAUDE_CONFIG_DIR/.claude.json, and on a
# machine signed in to a work account (the second Mac, 2026-12-12) every test session became a work-domain session
# whose prompt hook hid the test memories. An empty config dir means no account, as on a fresh install.
export CLAUDE_CONFIG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lessons-test-claude.XXXXXX")"
STAGES=("${@:-static unit server integration}")
[ "${STAGES[*]}" = "fast" ] && STAGES=(static unit)
STAGES=(${STAGES[*]})
FAILED=()
# Compose names a container project_service_1 (Docker Desktop 20.10 here) or project-service-1 (Docker 29 on the
# second Mac, Windows): find it by its compose labels instead of by name.
container_of() {
  docker ps -a --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME:-lessons-mem0}" \
    --filter "label=com.docker.compose.service=$1" --format '{{.Names}}' | head -1
}

# The test servers run with LESSONS_LOCAL_TOKEN=optional: they answer anyone on this machine without a token. They are
# stopped when the run ends, however it ends, if this run started them.
TEST_SERVERS_STARTED=0
stop_test_servers() {
  [ "$TEST_SERVERS_STARTED" = 1 ] || return 0
  docker compose --profile test stop -t 5 lessons-test lessons-test-b >/dev/null 2>&1 || echo "could not stop the test servers" >&2
}
trap stop_test_servers EXIT

stage() { echo; echo "=== $1"; }
fail() { FAILED+=("$1"); echo "--- FAILED: $1"; }

test_server_up() {
  # B is the second server for the replication tests (tests/integration/test_sync.py)
  TEST_SERVERS_STARTED=1
  docker compose --profile test up -d --build --no-deps lessons-test lessons-test-b >/dev/null 2>&1 || { echo "cannot start the test servers"; return 1; }
  for _ in $(seq 1 90); do curl -sf -m 2 localhost:18765/health >/dev/null && curl -sf -m 2 localhost:18865/health >/dev/null && return 0; sleep 1; done
  echo "test server not healthy"; docker logs --tail 20 "$(container_of lessons-test)" 2>&1 | grep -v httpx; return 1
}

for s in "${STAGES[@]}"; do
  case "$s" in
    static)
      stage "static: compile + pyflakes"
      ok=1
      for f in server.py selector.py events.py redaction.py migrations.py presence.py pathkey.py auth.py memory_sync.py sync/*.py tools/*.py tests/*/*.py; do
        "$PY" -m py_compile "$f" || ok=0
      done
      for f in hooks/*.py; do /usr/bin/python3 -m py_compile "$f" || ok=0; done
      if [ -x .venv/bin/python ]; then
        .venv/bin/python -m pyflakes server.py selector.py events.py redaction.py migrations.py presence.py pathkey.py auth.py memory_sync.py sync/*.py hooks/*.py tools/*.py tests/*.py tests/*/*.py || ok=0
      else
        echo "(pyflakes skipped: python3 -m venv .venv && .venv/bin/pip install pyflakes)"
      fi
      [ $ok = 1 ] && echo "ok" || fail static ;;
    unit)
      stage "unit (host)"
      "$PY" -m unittest discover -s tests/unit -t . 2>&1 | grep -v "ResourceWarning\|_warnings.warn\|tracemalloc" | tail -4
      [ "${PIPESTATUS[0]}" = 0 ] || fail "unit"
      stage "unit: hook logic under /usr/bin/python3"
      /usr/bin/python3 -m unittest tests.unit.test_hooks_logic 2>&1 | tail -3
      [ "${PIPESTATUS[0]}" = 0 ] || fail "unit-hooks-py39" ;;
    server)
      stage "server unit (in the test container)"
      if test_server_up; then
        docker exec "$(container_of lessons-test)" python -m unittest discover -s /app/tests/server_unit -t /app 2>&1 | grep -v "httpx\|INFO \|WARNING mem0\|qdrant" | tail -4
        [ "${PIPESTATUS[0]}" = 0 ] || fail server
      else fail server; fi ;;
    integration)
      stage "integration (API + hooks against the test server)"
      if test_server_up; then
        "$PY" -m unittest discover -s tests/integration -t . 2>&1 | grep -v "ResourceWarning\|_warnings.warn\|tracemalloc\|result = method" \
          | grep -E -A12 "^(FAIL|ERROR):|^Ran |^OK|^FAILED" | grep -v "^  File \"/opt\|^    [~^ ]*$"
        [ "${PIPESTATUS[0]}" = 0 ] || fail integration
      else fail integration; fi ;;
    *) echo "unknown stage: $s"; exit 2 ;;
  esac
done

echo
if [ ${#FAILED[@]} = 0 ]; then echo "ALL STAGES PASSED: ${STAGES[*]}"; exit 0; fi
echo "FAILED STAGES: ${FAILED[*]}"; exit 1
