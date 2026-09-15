# Take a shared resource for the whole run of the script that sources this, waiting in line if another session has
# it. Source at the very top, before any cd, then call:  hold <resource> "<purpose>" "$@"
#
# Why (2026-09-15): two sessions ran tests/run.sh at the same time. Both use the one test server and the one fake LLM
# port, and each rebuilds the test server from its own branch, so each broke the other's run and neither result meant
# anything. Locking was opt-in then; nobody took it.
#
# How: the script re-runs itself under `tools/resource.py run`, which waits in the first-come queue (printing who holds
# it and for what), renews the hold while the script runs, and releases it on exit, failure or Ctrl-C. A nested call
# (tests/run.sh started by tools/deploy.sh) sees the hold in its environment and goes straight on. With the memory
# server down there is nothing to lock against, so the script runs unlocked and says so.
hold() {
  local res="$1" purpose="$2"; shift 2
  local var
  var="LESSONS_HOLDING_$(printf '%s' "$res" | tr 'a-z-' 'A-Z_')"
  if [ -n "${!var:-}" ]; then return 0; fi
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if ! python3 "$here/tools/resource.py" status "$res" >/dev/null 2>&1; then
    echo "hold: memory server not answering; running without the $res lock" >&2
    return 0
  fi
  export "$var=1"
  exec python3 "$here/tools/resource.py" run "$res" --session "${CLAUDE_CODE_SESSION_ID:-cli-$$}" \
    --purpose "$purpose" --wait "${LESSONS_HOLD_WAIT:-3600}" --ttl 30 -- "$0" "$@"
}
