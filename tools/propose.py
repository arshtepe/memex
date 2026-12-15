#!/usr/bin/env python3
"""Store memory proposals in the running memory server as `proposed`: never recalled until lesson_approve.

    python3 tools/propose.py proposals.json

The file is a JSON list; each item has kind, scope, trigger, rule, evidence, and optionally said (the user's own
words), category, ages, breaks_when, verify, tags, provenance (default `inferred`). Review afterwards with
lessons_proposed, then lesson_approve / lesson_reject. A proposal that duplicates a stored memory in the same scope is
refused and listed. Works on macOS, Linux and Windows: the server image carries no tools/, so this copies
tools/import_memories.py into the lessons container and runs it there with the list on stdin.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME") or "lessons-mem0"     # pinned in .env (COMPOSE_PROJECT_NAME)


def container() -> str:
    names = subprocess.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={PROJECT}",
                            "--filter", "label=com.docker.compose.service=lessons", "--format", "{{.Names}}"],
                           capture_output=True, text=True).stdout.split()
    if not names:
        sys.exit("the lessons container is not running (docker compose up -d)")
    return names[0]


def main() -> int:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    with open(sys.argv[1], encoding="utf-8") as fh:
        items = json.load(fh)
    for it in items:
        it["status"] = "proposed"
        it.setdefault("evidence", "")
        it.setdefault("provenance", "inferred")
    c = container()
    subprocess.run(["docker", "cp", os.path.join(HERE, "import_memories.py"), f"{c}:/tmp/import_memories.py"], check=True)
    return subprocess.run(["docker", "exec", "-i", "-w", "/app", "-e", "PYTHONPATH=/app", c,
                           "python", "/tmp/import_memories.py"], input=json.dumps(items), text=True).returncode


if __name__ == "__main__":
    sys.exit(main())
