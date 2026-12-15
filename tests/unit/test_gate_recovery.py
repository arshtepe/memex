"""gate/gate.py recovery: which step it takes after how long, and how it tells a dead port from a silent one.

The silent case is the one that took memory down on the PC for three hours on 2026-10-01: Docker's port proxy
accepted every connection and answered nothing after a WSL update restarted Docker's engine.
"""
import asyncio
import importlib.util
import os
import socket
import threading
import unittest

GATE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "gate", "gate.py")


def load_gate():
    spec = importlib.util.spec_from_file_location("gate_under_test", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Decide(unittest.TestCase):
    def setUp(self):
        self.g = load_gate()
        self.g.RECOVER_AFTER = 180
        self.g.STEP_GAP = {"start_docker": 600, "compose_up": 300, "recreate": 900, "restart_docker": 900}

    def test_nothing_before_the_failure_is_old_enough(self):
        self.assertIsNone(self.g.decide(1000, None, True, True, {}))
        self.assertIsNone(self.g.decide(1000, 900, False, False, {}), "100 s of failure is a restart, not an outage")

    def test_the_first_step_that_applies(self):
        self.assertEqual(self.g.decide(1000, 800, False, False, {}), "start_docker")
        self.assertEqual(self.g.decide(1000, 800, True, False, {}), "compose_up")
        self.assertEqual(self.g.decide(1000, 800, True, True, {}), "recreate",
                         "running containers behind a port that answers nothing get recreated")

    def test_a_start_that_did_not_help_becomes_a_forced_restart(self):
        # 2026-10-13 PC: engine hung with Docker Desktop running; five starts did nothing for 50 minutes
        self.assertEqual(self.g.decide(1000, 800, False, False, {"start_docker": 850}), "restart_docker")
        self.assertEqual(self.g.decide(1000, 800, False, False, {"start_docker": 100}), "start_docker",
                         "a start from an earlier outage does not count")
        self.assertIsNone(self.g.decide(1000, 800, False, False, {"start_docker": 850, "restart_docker": 900}))

    def test_each_step_is_rate_limited(self):
        self.assertIsNone(self.g.decide(1000, 0, True, True, {"recreate": 500}))
        self.assertEqual(self.g.decide(1500, 0, True, True, {"recreate": 500}), "recreate")
        self.assertIsNone(self.g.decide(1000, 800, False, False, {"start_docker": 700}))


class Probe(unittest.TestCase):
    def setUp(self):
        self.g = load_gate()
        self.g.BACKEND_HOST = "127.0.0.1"

    def _serve(self, answer):
        port = free_port()
        ready, stop = threading.Event(), threading.Event()

        async def handle(r, w):
            if answer is None:                      # accept and say nothing, like the broken port proxy
                await asyncio.sleep(3)
            else:
                await r.readuntil(b"\r\n\r\n")
                w.write(answer)
                await w.drain()
            w.close()

        async def main():
            srv = await asyncio.start_server(handle, "127.0.0.1", port)
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.05)
            srv.close()

        t = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
        t.start()
        ready.wait(5)
        self.addCleanup(stop.set)
        return port

    def test_ok(self):
        self.g.BACKEND_PORT = self._serve(b'HTTP/1.1 200 OK\r\nContent-Length: 13\r\n\r\n{"ok": true}\n')
        self.assertEqual(asyncio.run(self.g.probe_health(timeout=2)), "ok")

    def test_refused(self):
        self.g.BACKEND_PORT = free_port()
        self.assertEqual(asyncio.run(self.g.probe_health(timeout=2)), "refused")

    def test_silent(self):
        self.g.BACKEND_PORT = self._serve(None)
        self.assertEqual(asyncio.run(self.g.probe_health(timeout=1)), "silent")

    def test_an_error_answer_is_not_health(self):
        self.g.BACKEND_PORT = self._serve(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(asyncio.run(self.g.probe_health(timeout=2)), "silent")


class OffInTheContainer(unittest.TestCase):
    def test_off_without_a_repo_dir(self):
        os.environ.pop("GATE_RECOVER_DIR", None)
        self.assertEqual(load_gate().RECOVER_DIR, "")


if __name__ == "__main__":
    unittest.main()


class Instrumentation(unittest.TestCase):
    """Logging only (2026-10-13): the PC gate's own port refused while its process kept running, with nothing logged."""

    def setUp(self):
        self.g = load_gate()
        self.lines = []
        self.g.log = self.lines.append

    def test_listening_reports_a_closed_port(self):
        port = free_port()
        self.assertNotEqual(self.g.listening("127.0.0.1", port), "ok")
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
            s.listen(1)
            self.assertEqual(self.g.listening("127.0.0.1", port), "ok")

    def test_a_handler_error_is_logged_and_counted(self):
        async def boom(r, w):
            raise RuntimeError("listener trouble")
        self.g._handle = boom
        asyncio.run(self.g.handle(None, None))
        self.assertEqual((self.g.STATS["errors"], self.g.STATS["active"]), (1, 0))
        self.assertIn("handler error: RuntimeError: listener trouble", self.lines[-1])

