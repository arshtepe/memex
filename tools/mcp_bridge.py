#!/usr/bin/env python3
"""stdio MCP server that forwards to the memory server's HTTP MCP endpoint, for clients other than Claude Code.

GitHub Copilot (CLI, VS Code, JetBrains) can only send fixed headers to an HTTP MCP server, which would mean writing
this device's token into their config files. Started as a command instead, this bridge reads the token the same way
the hooks do (hooks/server_auth.py: ~/.memex/token, or .server_token on a device using another machine's server) and
adds the session's memory domain from the folder it was started in. Nothing is written anywhere.

Each line on stdin is one JSON-RPC message; each answer goes to stdout as one line. The server runs stateless
(server.py), so every message is a plain POST and no session id is kept. Standard library only, Python 3.9+.

    python3 tools/mcp_bridge.py            # loom's mcp_server.py forwards memory tools through this
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds the token and the domain header to requests for SERVER, and only those

URL = server_auth.SERVER.rstrip("/") + "/mcp"
TIMEOUT = float(os.environ.get("MEMEX_BRIDGE_TIMEOUT", "120"))


def answers(body: bytes, content_type: str) -> list[dict]:
    """The JSON-RPC messages in a response: plain JSON, or the data lines of a server-sent event stream."""
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return []
    if "text/event-stream" in content_type:
        out, data = [], []
        for line in text.splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line.strip() and data:
                try:
                    out.append(json.loads("\n".join(data)))
                except ValueError:
                    pass
                data = []
        return out
    doc = json.loads(text)
    return doc if isinstance(doc, list) else [doc]


def forward(msg: dict) -> list[dict]:
    req = urllib.request.Request(URL, data=json.dumps(msg).encode(), method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return answers(r.read(), r.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        return [error(msg, f"memory server answered HTTP {e.code}: {detail}")]
    except Exception as e:  # noqa: BLE001  down, refused, timed out: the client gets an error, not a hang
        return [error(msg, f"memory server unreachable at {URL}: {type(e).__name__}: {e}")]


def error(msg: dict, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32000, "message": text}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue                       # MCP clients do not batch; nothing sensible to do with one
        out = forward(msg)
        if "id" not in msg or msg.get("id") is None:
            continue                       # a notification: nothing goes back
        for a in out:
            sys.stdout.write(json.dumps(a) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
