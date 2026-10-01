#!/usr/bin/env python3
"""headersHelper for Claude Code's MCP connection to the memory server.

Claude Code runs it at connect (and again after a 401) and sends what it prints as request headers, so the token
lives only in a file readable by the user, never in .claude.json: ~/.memex/token on a machine that runs the server,
~/.claude/lessons-mem0/.server_token on a device that uses another machine's server (LESSONS_TOKEN_FILE overrides).
Prints {} when there is none.
"""
import json
import os

paths = [os.environ["LESSONS_TOKEN_FILE"]] if os.environ.get("LESSONS_TOKEN_FILE") else [
    os.path.expanduser("~/.memex/token"), os.path.expanduser("~/.claude/lessons-mem0/.server_token")]
token = ""
for path in paths:
    try:
        with open(path) as fh:
            token = fh.read().strip()
    except OSError:
        continue
    if token:
        break
print(json.dumps({"Authorization": f"Bearer {token}"} if token else {}))
