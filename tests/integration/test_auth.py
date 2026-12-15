"""The LAN port requires a device token for everything. The trusted (loopback) port does too in production; the test
server runs LESSONS_LOCAL_TOKEN=optional so these tests can call it without one (tests/unit/test_auth_local.py covers
the required mode).
Every route the app actually registers is probed, not a hand-written list, so a new route cannot slip through."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
from support import api  # noqa: E402


def call(base, method, path, token=None, body=None, headers=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def routes():
    """(path, methods) for every route of the real app, listed inside the test container."""
    code = ("import server, json; app = server.mcp.streamable_http_app(host='0.0.0.0');"
            "print(json.dumps([[r.path, sorted(getattr(r, 'methods', None) or ['GET'])] for r in app.routes]))")
    out = subprocess.run(["docker", "exec", api.CONTAINER, "python", "-c", code], capture_output=True, text=True, timeout=120).stdout
    return json.loads(out.strip().splitlines()[-1])


def wait_unblocked():
    time.sleep(3.5)          # the test server blocks an address for 3s after 5 failures


class LanPort(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.routes = routes()

    def setUp(self):
        wait_unblocked()

    def test_every_route_refuses_without_a_token(self):
        self.assertGreaterEqual(len(self.routes), 19, self.routes)          # 19 on 2026-09-11; more is fine
        open_ = []
        for path, _methods in self.routes:
            p = path.replace("{", "").replace("}", "")
            # every method on every path, not just the declared ones: /mcp is a mount and lists no methods
            for m in ("GET", "POST", "PUT", "DELETE"):
                code, body = call(api.LAN, m, p, body={} if m in ("POST", "PUT", "PATCH", "DELETE") else None)
                if p == "/health":
                    self.assertEqual((code, json.loads(body)), (200, {"ok": True}), "health says nothing more without a token")
                elif p.startswith("/sync/") and code == 404:
                    pass                                                    # server-to-server sync lives on its own port
                elif code not in (401, 429):
                    open_.append((m, p, code))
                if code == 429:
                    wait_unblocked()
        self.assertEqual(open_, [], "reachable on the LAN port without a token")

    def test_mcp_needs_a_token_and_works_with_one(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        self.assertEqual(call(api.LAN, "POST", "/mcp", body=init)[0], 401)
        self.assertEqual(call(api.LAN, "POST", "/mcp", token=api.TOKENS["dev-a"], body=init)[0], 200)

    def test_wrong_token_and_header_forms(self):
        self.assertEqual(call(api.LAN, "GET", "/presence", token="not-a-real-token")[0], 401)
        self.assertEqual(call(api.LAN, "GET", "/presence", headers={"Authorization": api.TOKENS["dev-a"]})[0], 401, "no Bearer prefix")
        self.assertEqual(call(api.LAN, "GET", "/presence", headers={"X-Lessons-Token": api.TOKENS["dev-a"]})[0], 200)

    def test_repeated_failures_block_the_address_even_with_a_right_guess_later(self):
        for _ in range(5):
            call(api.LAN, "GET", "/presence", token="guess")
        code, body = call(api.LAN, "GET", "/presence", token="guess-6")
        self.assertEqual(code, 429, body)
        self.assertEqual(call(api.LAN, "GET", "/presence", token=api.TOKENS["dev-a"])[0], 200, "a real token still gets in")

    def test_trusted_port_needs_no_token(self):
        self.assertEqual(call(api.BASE, "GET", "/presence")[0], 200)
        code, body = call(api.BASE, "GET", "/health")
        self.assertIn("points", json.loads(body))

    def test_websocket_upgrade_is_refused_without_a_token(self):
        code, _ = call(api.LAN, "GET", "/mcp", headers={"Connection": "Upgrade", "Upgrade": "websocket",
                                                        "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="})
        self.assertIn(code, (401, 403, 429), code)


class Client(unittest.TestCase):
    """hooks/server_auth.py: a device's hooks add its token for the memory server and nowhere else."""

    def test_token_goes_to_the_server_only(self):
        code = ("import os, sys, urllib.request; sys.path.insert(0, 'hooks'); import server_auth;"
                "r1 = urllib.request.Request(server_auth.SERVER + '/presence'); r2 = urllib.request.Request('http://example.invalid/x');"
                "h = server_auth._Auth(); h.http_request(r1); h.http_request(r2);"
                "print(bool(r1.unredirected_hdrs.get('Authorization')), bool(r2.unredirected_hdrs.get('Authorization')))")
        env = dict(os.environ, LESSONS_SERVER=api.LAN, LESSONS_TOKEN=api.TOKENS["dev-a"])
        out = subprocess.run(["/usr/bin/python3", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(out.stdout.split(), ["True", "False"], out.stderr)

    def test_a_device_hook_works_over_the_lan_port(self):
        env = dict(os.environ, LESSONS_SERVER=api.LAN, LESSONS_TOKEN=api.TOKENS["dev-a"],
                   LESSONS_HOOK_LOG_DIR=os.path.join(ROOT, "logs-test"))
        p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", "session_start.py")], env=env, capture_output=True,
                           text=True, timeout=40, input=json.dumps({"session_id": api.sid("DH"), "cwd": ROOT, "source": "startup"}))
        self.assertIn("# Memories from past sessions", p.stdout)
        env["LESSONS_TOKEN"] = "wrong"
        p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", "session_start.py")], env=env, capture_output=True,
                           text=True, timeout=40, input=json.dumps({"session_id": api.sid("DI"), "cwd": ROOT, "source": "startup"}))
        self.assertEqual(p.returncode, 0, "a hook fails open, never blocks a session")
        self.assertNotIn("# Memories from past sessions", p.stdout)


if __name__ == "__main__":
    unittest.main()
