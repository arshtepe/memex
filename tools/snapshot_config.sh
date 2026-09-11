#!/bin/sh
# CLAUDE.md and the hook wiring live in ~/.claude, outside this repo, but they are half of how the memory
# system behaves. Copy them in before committing so a diff shows when they changed.
set -e
here="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$here/config"
cp "$HOME/.claude/CLAUDE.md" "$here/config/CLAUDE.md"
python3 -c "import json,os;s=json.load(open(os.path.expanduser('~/.claude/settings.json')));json.dump({'hooks':s.get('hooks',{})},open('$here/config/settings.hooks.json','w'),indent=2)"
[ -f "$HOME/automation-space/config.json" ] && cp "$HOME/automation-space/config.json" "$here/config/automation-space.config.json"
[ -f "$HOME/.claude/scheduled-tasks/memory-daily-review/SKILL.md" ] && cp "$HOME/.claude/scheduled-tasks/memory-daily-review/SKILL.md" "$here/config/memory-daily-review.SKILL.md"
