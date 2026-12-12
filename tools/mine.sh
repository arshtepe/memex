#!/bin/bash
# Weekly miner: correction episodes -> proposed memories, reviewed before they are ever recalled.
#
#   ./mine.sh [days] [--backend local|claude] [--dry]
#
# Default backend is the local model in LM Studio (MLX, native on Apple Silicon): free, unattended, and
# it holds the whole week in one context so it can spot situations that recur across episodes. Start it
# with `lms server start` and load a model. --backend claude sends the same prompt to `claude -p`
# instead, which costs subscription quota but is the quality baseline.
#
# Proposals land with status=proposed. Nothing here can inject into a session: review with
# lessons_proposed, then lesson_approve / lesson_reject.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DAYS="${1:-7}"; shift || true
BACKEND="local"; DRY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --backend) BACKEND="$2"; shift 2 ;;
    --dry) DRY=1; shift ;;
    *) shift ;;
  esac
done

EP="$(mktemp -t episodes)"
python3 "$HERE/mine_episodes.py" "$DAYS" > "$EP"
echo "episodes: $(grep -c '^   ARTEM:' "$EP" || true) over $DAYS days ($(wc -c < "$EP" | tr -d ' ') bytes) -> $EP"

if [ -n "$DRY" ]; then
  echo "--- prompt ---"; cat "$HERE/../prompts/mine.txt"; echo "--- (dry run, nothing sent or written) ---"; exit 0
fi

OUT="$(mktemp -t proposals).json"
case "$BACKEND" in
  local)
    python3 "$HERE/local_llm.py" --check || { echo "  -> start LM Studio (lms server start) and load a model, or use --backend claude"; exit 1; }
    python3 "$HERE/local_llm.py" --prompt-file "$HERE/../prompts/mine.txt" --input-file "$EP" \
            --effort low --json --stats > "$OUT"
    ;;
  claude)
    { cat "$HERE/../prompts/mine.txt"; cat "$EP"; } | claude -p --output-format text > "$OUT.raw"
    python3 -c "
import json,re,sys
raw=open('$OUT.raw').read()
m=re.search(r'\[.*\]', raw, re.S)
if not m: sys.exit('no JSON array in the model output; see $OUT.raw')
json.dump(json.loads(m.group(0)), open('$OUT','w'), indent=1)"
    ;;
  *) echo "unknown backend: $BACKEND"; exit 2 ;;
esac

python3 - "$OUT" <<'PY'
import json, sys
items = json.load(open(sys.argv[1]))
for it in items:
    it["status"] = "proposed"
    it.setdefault("evidence", "")
    it.setdefault("provenance", "inferred")
json.dump(items, open(sys.argv[1], "w"), indent=1)
print(f"{len(items)} proposals -> {sys.argv[1]}")
PY
docker exec -i "$(cd "$HERE/.." && docker compose ps -q lessons)" python -c "$(cat "$HERE/import_memories.py")" < "$OUT"
echo "Review with: lessons_proposed, then lesson_approve / lesson_reject."
