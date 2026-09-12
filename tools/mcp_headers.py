#!/usr/bin/env python3
"""headersHelper for Claude Code's MCP connection to the memory server from another device.

Claude Code runs it at connect (and again after a 401) and sends what it prints as request headers, so the token
lives only in ~/.claude/lessons-mem0/.server_token, never in .claude.json. Prints {} when there is no token (the
Mac hosting the server needs none).
"""
import json
import os

path = os.environ.get("LESSONS_TOKEN_FILE") or os.path.expanduser("~/.claude/lessons-mem0/.server_token")
try:
    with open(path) as fh:
        token = fh.read().strip()
except OSError:
    token = ""
print(json.dumps({"Authorization": f"Bearer {token}"} if token else {}))
