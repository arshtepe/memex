#!/usr/bin/env python3
"""headersHelper for Claude Code's MCP connection to the memory server.

Claude Code runs it at connect (and again after a 401) and sends what it prints as request headers, so the token
lives only in a file readable by the user, never in .claude.json: ~/.memex/token on a machine that runs the server,
~/.memex/memex/.server_token on a device that uses another machine's server (LESSONS_TOKEN_FILE overrides).
Prints {} when there is none.
"""
import json
import os

paths = [os.environ["LESSONS_TOKEN_FILE"]] if os.environ.get("LESSONS_TOKEN_FILE") else [
    os.path.expanduser("~/.memex/token"), os.path.expanduser("~/.memex/memex/.server_token")]
token = ""
for path in paths:
    try:
        with open(path) as fh:
            token = fh.read().strip()
    except OSError:
        continue
    if token:
        break
headers = {"Authorization": f"Bearer {token}"} if token else {}
try:                    # the session's memory domain (scopes.json "domains"): by account email or project org
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
    import scopes
    dom = scopes.domain_for(os.getcwd())
    if dom:
        headers["X-Memex-Domain"] = dom
except Exception:  # noqa: BLE001  without it the session simply gets every memory, as before
    pass
print(json.dumps(headers))
