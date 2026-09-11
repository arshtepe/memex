"""A stand-in for the LAN LM Studio box, so selector behaviour in tests is decided by the test, not a model.

It speaks the two endpoints the code uses (/v1/chat/completions and /api/v0/models) and takes orders on
/_control:  {"mode": "ids", "ids": ["abcd1234"]}   answer with those ids
            {"mode": "none"}                         answer NONE
            {"mode": "error", "status": 500}         fail the request
            {"mode": "sleep", "seconds": 3}          answer NONE after a delay
            {"mode": "unloaded"}                     /api/v0/models lists nothing loaded
Every chat request is kept, so a test can assert what the server actually sent (GET /_requests).
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 18799


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.mode, self.requests = {"mode": "none"}, []


STATE = _State()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/_requests"):
            with STATE.lock:
                return self._send(200, STATE.requests)
        if self.path.startswith("/api/v0/models") or self.path.startswith("/v1/models"):
            loaded = STATE.mode.get("mode") != "unloaded"
            return self._send(200, {"data": [{"id": "fake-selector", "type": "llm", "state": "loaded" if loaded else "not-loaded"}]})
        self._send(404, {"error": "no such path"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path == "/_control":
            with STATE.lock:
                if body.get("reset"):
                    STATE.reset()
                else:
                    STATE.mode = body
            return self._send(200, {"ok": True})
        if not self.path.endswith("/chat/completions"):
            return self._send(404, {"error": "no such path"})
        with STATE.lock:
            STATE.requests.append(body)
            mode = dict(STATE.mode)
        m = mode.get("mode")
        if m == "error":
            return self._send(int(mode.get("status") or 500), {"error": {"message": "fake failure"}})
        if m == "sleep":
            time.sleep(float(mode.get("seconds") or 1))
        text = ", ".join(mode.get("ids") or []) if m == "ids" else "NONE"
        self._send(200, {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 3}})


_server: ThreadingHTTPServer | None = None


def start() -> None:
    """Idempotent: one fake per test process, localhost only: Docker Desktop still reaches it as host.docker.internal."""
    global _server
    if _server:
        return
    _server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=_server.serve_forever, daemon=True).start()


def stop() -> None:
    """Shut the fake down: the server under test then gets "connection refused", like LM Studio stopped."""
    global _server
    if _server:
        _server.shutdown()
        _server.server_close()
        _server = None


def control(**mode) -> None:
    with STATE.lock:
        if mode.get("reset"):
            STATE.reset()
        else:
            STATE.mode = mode


def requests() -> list[dict]:
    with STATE.lock:
        return list(STATE.requests)
