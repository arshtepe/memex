"""A stand-in for the LAN LM Studio box, so selector behaviour in tests is decided by the test, not a model.

It speaks the two endpoints the code uses (/v1/chat/completions and /api/v0/models) and takes orders on
/_control:  {"mode": "ids", "ids": ["abcd1234"]}   answer with those ids
            {"mode": "none"}                         answer NONE
            {"mode": "error", "status": 500}         fail the request
            {"mode": "sleep", "seconds": 3}          answer NONE after a delay
            {"mode": "unloaded"}                     /api/v0/models lists nothing loaded
            {"mode": "none", "loaded": ["a", "b"]}   those model ids are loaded (default: fake-selector)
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
            if STATE.mode.get("mode") == "unloaded":
                loaded = []
            else:                          # {"loaded": ["a", "b"]} in any mode: which model ids count as loaded
                loaded = STATE.mode.get("loaded") or ["fake-selector"]
            ids = sorted(set(loaded) | {"fake-selector"})
            ctx = STATE.mode.get("context") or 60160
            return self._send(200, {"data": [{"id": i, "type": "llm", "state": "loaded" if i in loaded else "not-loaded",
                                              "loaded_context_length": ctx} for i in ids]})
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
        anthropic = self.path.endswith("/v1/messages")
        if not (anthropic or self.path.endswith("/chat/completions")):
            return self._send(404, {"error": "no such path"})
        with STATE.lock:
            # the headers ride along so a test can check the key was sent, never its value
            STATE.requests.append(dict(body, _auth=bool(self.headers.get("x-api-key") or self.headers.get("Authorization"))))
            mode = dict(STATE.mode)
        m = mode.get("mode")
        if m == "error":
            err = {"type": "error", "error": {"type": "api_error", "message": "fake failure"}} if anthropic else \
                {"error": {"message": "fake failure"}}
            return self._send(int(mode.get("status") or 500), err)
        if m == "sleep":
            time.sleep(float(mode.get("seconds") or 1))
        text = ", ".join(mode.get("ids") or []) if m == "ids" else "NONE"
        if anthropic:                      # the Messages API shape the anthropic SDK parses
            refusal = m == "refusal"
            return self._send(200, {
                "id": "msg_fake", "type": "message", "role": "assistant", "model": body.get("model", "fake"),
                "content": [] if refusal else [{"type": "text", "text": text}],
                "stop_reason": "refusal" if refusal else "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 3, "cache_read_input_tokens": 100,
                          "cache_creation_input_tokens": 0}})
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
