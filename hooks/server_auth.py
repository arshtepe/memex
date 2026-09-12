"""Adds this device's token to requests for the memory server, and only those. Import once per process.

On the Mac that hosts the server there is no token file and nothing changes: the loopback port needs none. On
another device, ~/.claude/lessons-mem0/.server_token (or LESSONS_TOKEN / LESSONS_TOKEN_FILE) holds its token and
LESSONS_SERVER points at the host's LAN port. The token is added only to URLs under LESSONS_SERVER, so it never
reaches another host (LM Studio, Qdrant, an API a script calls).
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import os
import urllib.request

SERVER = os.environ.get("LESSONS_SERVER", "http://127.0.0.1:8765")


def _token() -> str:
    if os.environ.get("LESSONS_TOKEN"):
        return os.environ["LESSONS_TOKEN"].strip()
    path = os.environ.get("LESSONS_TOKEN_FILE") or os.path.expanduser("~/.claude/lessons-mem0/.server_token")
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


TOKEN = _token()


class _Auth(urllib.request.BaseHandler):
    handler_order = 400

    def http_request(self, req):
        if TOKEN and req.full_url.startswith(SERVER.rstrip("/") + "/"):
            req.add_unredirected_header("Authorization", "Bearer " + TOKEN)
        return req

    https_request = http_request


if TOKEN:
    urllib.request.install_opener(urllib.request.build_opener(_Auth()))
