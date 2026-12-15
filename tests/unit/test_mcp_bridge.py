"""tools/mcp_bridge.py: stdio MCP to the memory server's HTTP endpoint, with this device's token (loom's
MCP server forwards memory tools through it)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "hooks"))
sys.path.insert(0, os.path.join(ROOT, "tools"))


class Bridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.got = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cls.got.append((dict(self.headers), body))
                if "id" not in body:
                    self.send_response(202)
                    self.end_headers()
                    return
                out = ("event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"ok": 1}})
                       + "\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        cls.httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.server = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def run_bridge(self, lines):
        env = {**os.environ, "LESSONS_SERVER": self.server, "LESSONS_TOKEN": "tok-123"}
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "mcp_bridge.py")], input="\n".join(lines) + "\n",
                           capture_output=True, text=True, env=env, timeout=30)
        return [json.loads(l) for l in r.stdout.splitlines() if l.strip()]

    def test_requests_go_through_with_the_token_and_answers_come_back(self):
        out = self.run_bridge([json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}),
                               json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})])
        self.assertEqual(out, [{"jsonrpc": "2.0", "id": 7, "result": {"ok": 1}}], "a notification gets no line back")
        self.assertEqual(self.got[-2][0].get("Authorization"), "Bearer tok-123")

    def test_an_unreachable_server_is_an_error_answer_not_a_hang(self):
        env = {**os.environ, "LESSONS_SERVER": "http://127.0.0.1:9", "LESSONS_TOKEN": "t"}
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "mcp_bridge.py")],
                           input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n",
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertIn("unreachable", json.loads(r.stdout)["error"]["message"])

    def test_plain_json_answers_parse_too(self):
        import mcp_bridge
        self.assertEqual(mcp_bridge.answers(b'{"id": 1}', "application/json"), [{"id": 1}])


if __name__ == "__main__":
    unittest.main()
