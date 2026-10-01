"""auth.py on the trusted (loopback) port: the machine's own token, the grace mode for sessions started before it,
and the refusal of anything a web page can send (an Origin header, a Host that is not this machine)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import auth  # noqa: E402

TOKEN = "local-test-token"


def ask(headers: dict, path="/presence", port=8765) -> int:
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["state"]["device"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    sent = []

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "path": path, "client": ("172.18.0.5", 5000), "server": ("172.18.0.3", port),
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(auth.TokenAuth(app)(scope, None, send))
    return sent[0]["status"]


class TrustedPort(unittest.TestCase):
    def setUp(self):
        fd, self.file = tempfile.mkstemp()
        with os.fdopen(fd, "w") as fh:
            json.dump({"devices": [{"name": "local-mac", "sha256": hashlib.sha256(TOKEN.encode()).hexdigest()}]}, fh)
        self.saved = auth.TOKENS_FILE, auth.LOCAL_TOKEN
        auth.TOKENS_FILE, auth._mtime = self.file, -1.0

    def tearDown(self):
        auth.TOKENS_FILE, auth.LOCAL_TOKEN = self.saved
        auth._mtime = -1.0
        os.unlink(self.file)

    def test_the_machine_token_gets_in(self):
        for mode in ("optional", "required"):
            auth.LOCAL_TOKEN = mode
            self.assertEqual(ask({"Host": "127.0.0.1:8765", "Authorization": "Bearer " + TOKEN}), 200, mode)

    def test_without_a_token_only_the_grace_mode_lets_it_through(self):
        auth.LOCAL_TOKEN = "optional"
        self.assertEqual(ask({"Host": "127.0.0.1:8765"}), 200)
        auth.LOCAL_TOKEN = "required"
        self.assertEqual(ask({"Host": "127.0.0.1:8765"}), 401)
        self.assertEqual(ask({"Host": "127.0.0.1:8765", "Authorization": "Bearer wrong"}), 401)
        self.assertEqual(ask({"Host": "127.0.0.1:8765"}, path="/health"), 200, "health still tells down from refused")

    def test_what_a_web_page_sends_is_refused_even_with_the_token(self):
        for mode in ("optional", "required"):
            auth.LOCAL_TOKEN = mode
            self.assertEqual(ask({"Host": "127.0.0.1:8765", "Origin": "https://evil.example"}), 403)
            self.assertEqual(ask({"Host": "127.0.0.1:8765", "Origin": "null", "Authorization": "Bearer " + TOKEN}), 403)
            self.assertEqual(ask({"Host": "evil.example:8765"}), 403, "DNS rebinding")
            self.assertEqual(ask({}), 403, "no Host at all")

    def test_the_names_this_machine_answers_to(self):
        auth.LOCAL_TOKEN = "optional"
        for host in ("127.0.0.1:8765", "localhost:18765", "localhost", "[::1]:8765", "lessons:8765", "gate", "host.docker.internal:8765"):
            self.assertEqual(ask({"Host": host}), 200, host)
        self.assertEqual(ask({"Host": "127.0.0.1.evil.example"}), 403)

    def test_the_lan_port_is_unchanged(self):
        auth.LOCAL_TOKEN = "optional"
        self.assertEqual(ask({"Host": "100.90.162.25:8766", "Authorization": "Bearer " + TOKEN}, port=8766), 200)
        self.assertEqual(ask({"Host": "100.90.162.25:8766", "Origin": "x", "Authorization": "Bearer " + TOKEN}, port=8766), 200)


class Clients(unittest.TestCase):
    """The hooks and Claude Code's MCP connection read ~/.memex/token first, the device file second."""

    def run_with_home(self, files: dict, code: str) -> str:
        import subprocess
        home = tempfile.mkdtemp()
        for rel, body in files.items():
            os.makedirs(os.path.dirname(os.path.join(home, rel)), exist_ok=True)
            with open(os.path.join(home, rel), "w") as fh:
                fh.write(body)
        env = {k: v for k, v in os.environ.items() if not k.startswith("LESSONS_TOKEN")}
        env["HOME"] = home
        return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=20).stdout.strip()

    def test_the_memex_token_wins_and_the_device_file_is_the_fallback(self):
        hook = "import sys; sys.path.insert(0, 'hooks'); import server_auth; print(server_auth._token())"
        helper = "import runpy; runpy.run_path('tools/mcp_headers.py')"
        both = {".memex/token": "A\n", ".claude/lessons-mem0/.server_token": "B\n"}
        self.assertEqual(self.run_with_home(both, hook), "A")
        self.assertEqual(json.loads(self.run_with_home(both, helper)), {"Authorization": "Bearer A"})
        device = {".claude/lessons-mem0/.server_token": "B\n"}
        self.assertEqual(self.run_with_home(device, hook), "B")
        self.assertEqual(json.loads(self.run_with_home({}, helper)), {})


if __name__ == "__main__":
    unittest.main()
