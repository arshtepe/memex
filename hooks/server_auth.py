"""Adds this device's token to requests for the memory server, and only those. Import once per process.

On a machine that runs the server, the token is ~/.memex/token (created by tools/install_gate.py; the server's
loopback port asks for it, see auth.py). On another device, ~/.claude/lessons-mem0/.server_token holds its token and
LESSONS_SERVER points at the host's LAN port. LESSONS_TOKEN / LESSONS_TOKEN_FILE override both. The token is added only to URLs under LESSONS_SERVER, so it never
reaches another host (LM Studio, Qdrant, an API a script calls).
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import os
import urllib.request

SERVER = os.environ.get("LESSONS_SERVER", "http://127.0.0.1:8765")


def _token() -> str:
    if os.environ.get("LESSONS_TOKEN"):
        return os.environ["LESSONS_TOKEN"].strip()
    paths = [os.environ["LESSONS_TOKEN_FILE"]] if os.environ.get("LESSONS_TOKEN_FILE") else [
        os.path.expanduser("~/.memex/token"), os.path.expanduser("~/.claude/lessons-mem0/.server_token")]
    for path in paths:
        try:
            with open(path) as fh:
                token = fh.read().strip()
        except OSError:
            continue
        if token:
            return token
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
