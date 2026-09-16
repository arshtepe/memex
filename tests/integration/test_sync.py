"""Two servers replicating each other (sync/ + memory_sync.py) against the two real test servers: A (lessons-test, node test-a) and
B (lessons-test-b, node test-b). They pair the way a person would, with B's code typed into A, and then every write on
either side must reach the other, including while one of them was down.

Classes run in name order; WrongCodes is last because it locks B's pairing and blocks A's address for a moment."""
from __future__ import annotations

import json
import os
import ssl
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
from support import api, fake_llm  # noqa: E402

A, B = api.BASE, api.BASE_B
SYNC_A, SYNC_B = "https://127.0.0.1:18767", "https://127.0.0.1:18867"
URL_A, URL_B = "https://lessons-test:8767", "https://lessons-test-b:8767"      # how the servers reach each other


def until(fn, timeout=30.0, every=0.5):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() > end:
            return v
        time.sleep(every)


def record(base, trigger, rule):
    out = api.mcp("lesson_record", {"trigger": trigger, "rule": rule, "evidence": "sync test", "kind": "finding",
                                    "scope": "repo:synctest", "force": True}, base=base)
    assert "Recorded " in out, out
    return out.split("Recorded ", 1)[1].split(" ", 1)[0]


def on_a(mem):
    return api.point(mem, api.COLLECTION)


def on_b(mem):
    return api.point(mem, api.COLLECTION_B)


def vector(mem, collection):
    body = json.dumps({"ids": [mem], "with_vector": True}).encode()
    r = json.loads(urllib.request.urlopen(urllib.request.Request(f"{api.QDRANT}/collections/{collection}/points", data=body,
                                                                headers={"Content-Type": "application/json"}), timeout=10).read())
    return [round(x, 5) for x in r["result"][0]["vector"]]


def sync_now():
    api.post("/sync/now", {}, base=A)
    api.post("/sync/now", {}, base=B)


def pause(flag):
    for base in (A, B):
        api.post("/sync/pause", {"paused": flag}, base=base)


def pair():
    code, body = api.get("/sync/code", base=B)
    assert code == 200, body
    return api.post("/sync/connect", {"url": URL_B, "my_url": URL_A, "code": body["code"]}, base=A, timeout=60)


def raw_https(url, method, path, body=None, headers=None):
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    req = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def setUpModule():
    fake_llm.start()
    api.reset_store()
    api.reset_store(api.COLLECTION_B, api.CONTAINER_B, B)
    until(lambda: api.get("/sync/status", base=A)[0] == 200 and api.get("/sync/status", base=B)[0] == 200, 30)


class Pairing(unittest.TestCase):
    def test_1_code_typed_on_one_side_pairs_both(self):
        existing = record(A, f"Existing before pairing {time.time()}", "was here first")
        code, body = pair()
        self.assertEqual((code, body.get("peer")), (200, "test-b"), body)
        a, b = api.get("/sync/status", base=A)[1], api.get("/sync/status", base=B)[1]
        self.assertEqual([p["name"] for p in a["peers"]], ["test-b"])
        self.assertEqual([(p["name"], p["url"]) for p in b["peers"]], [("test-a", URL_A)])
        self.assertTrue(until(lambda: on_b(existing)), "a memory from before pairing reaches the new peer")
        self.assertEqual(on_b(existing)["data"], on_a(existing)["data"])
        self.assertEqual(on_b(existing)["user_id"], "test")

    def test_2_the_code_does_not_pair_twice(self):
        code, body = api.get("/sync/code", base=B)
        used = body["code"]
        self.assertEqual(api.post("/sync/connect", {"url": URL_B, "my_url": URL_A, "code": used}, base=A, timeout=60)[0], 200)
        code, body = api.post("/sync/connect", {"url": URL_B, "my_url": URL_A, "code": used}, base=A, timeout=60)
        self.assertEqual(code, 400, body)
        time.sleep(3.5)                               # the refused attempt counts toward B's per-address block


class Replication(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not api.get("/sync/status", base=A)[1]["peers"]:
            assert pair()[0] == 200

    def tearDown(self):
        pause(False)

    def test_writes_on_either_side_reach_the_other(self):
        a = record(A, f"Before rotating the orange giraffe deploy keys {time.time()}", "check the giraffe checklist first")
        b = record(B, f"Written on B {time.time()}", "from B")
        same = lambda m: (on_a(m) or {}).get("data") and all((on_a(m) or {}).get(k) == (on_b(m) or {}).get(k)  # noqa: E731
                                                          for k in ("data", "status", "scope", "kind", "trigger", "rule"))
        self.assertTrue(until(lambda: same(a) and same(b)), "both directions within seconds")
        self.assertEqual(vector(a, api.COLLECTION), vector(a, api.COLLECTION_B), "the replica is embedded, not just stored")
        self.assertEqual(vector(b, api.COLLECTION), vector(b, api.COLLECTION_B))

    def test_concurrent_feedback_on_both_sides_adds_up(self):
        mid = record(A, f"Feedback both sides {time.time()}", "rule")
        self.assertTrue(until(lambda: on_b(mid)))
        pause(True)
        api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "helped", "note": "on A"}, base=A)
        api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "helped", "note": "on B"}, base=B)
        sync_now()
        sync_now()
        pa, pb = on_a(mid), on_b(mid)
        for p in (pa, pb):
            self.assertEqual(p["times_helped"], 2, p)
            self.assertAlmostEqual(p["confidence"], 0.8, places=6)
            self.assertIn("on A", p["evidence"])
            self.assertIn("on B", p["evidence"])
        self.assertEqual(pa["evidence"], pb["evidence"], "both sides end identical")

    def test_a_server_that_was_down_catches_up(self):
        subprocess.run(["docker", "stop", api.CONTAINER_B], check=True, capture_output=True)
        try:
            mid = record(A, f"While B was down {time.time()}", "rule")
            api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "confirmed", "note": "while down"}, base=A)
            time.sleep(2)                             # A's worker fails against B a few times meanwhile
            peer = api.get("/sync/status", base=A)[1]["peers"][0]
            self.assertTrue(peer.get("error"), peer)
        finally:
            subprocess.run(["docker", "start", api.CONTAINER_B], check=True, capture_output=True)
        self.assertTrue(api.healthy(90, base=B))
        self.assertTrue(until(lambda: (on_b(mid) or {}).get("times_confirmed") == on_a(mid).get("times_confirmed")
                              and "while down" in (on_b(mid) or {}).get("evidence", ""), 60))

    def test_delete_reaches_the_other_side(self):
        mid = record(B, f"To be deleted {time.time()}", "rule")
        self.assertTrue(until(lambda: on_a(mid)))
        out = subprocess.run(["docker", "exec", api.CONTAINER_B, "python", "-c", f"import server; server.memory.delete('{mid}')"],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertIsNone(on_b(mid))
        self.assertTrue(until(lambda: on_a(mid) is None), "the tombstone reaches A")

    def test_concurrent_supersede_is_flagged_for_review_on_both(self):
        mid = record(A, f"Superseded twice {time.time()}", "first")
        self.assertTrue(until(lambda: on_b(mid)))
        pause(True)
        api.mcp("lesson_supersede", {"id": mid[:8], "rule": "A's version", "reason": "test"}, base=A)
        api.mcp("lesson_supersede", {"id": mid[:8], "rule": "B's version", "reason": "test"}, base=B)
        succ_a, succ_b = on_a(mid)["superseded_by"], on_b(mid)["superseded_by"]
        self.assertNotEqual(succ_a, succ_b)
        sync_now()
        sync_now()
        for p in (on_a(mid), on_b(mid)):
            self.assertEqual(p["status"], "superseded")
            self.assertIn(succ_a, p.get("needs_review") or [], p)
            self.assertIn(succ_b, p.get("needs_review") or [], p)
        self.assertEqual(on_a(mid)["superseded_by"], on_b(mid)["superseded_by"], "both pick the same winner")
        self.assertTrue(on_a(succ_b) and on_b(succ_a), "both successors exist on both servers")


class Security(unittest.TestCase):
    def test_unsigned_or_forged_ops_are_refused_on_the_sync_port(self):
        time.sleep(3.5)
        self.assertEqual(raw_https(SYNC_A, "GET", "/sync/ops?after=0"), 401)
        forged = {"X-Lessons-Node": "test-b", "X-Lessons-Time": str(int(time.time())), "X-Lessons-Signature": "A" * 88}
        self.assertEqual(raw_https(SYNC_A, "POST", "/sync/ops", {"ops": []}, forged), 401)
        time.sleep(3.5)

    def test_the_sync_port_serves_only_sync(self):
        for path in ("/sync/code", "/sync/status", "/sync/connect", "/sync/now", "/presence", "/mcp", "/health"):
            method = "GET" if path in ("/sync/code", "/sync/status", "/presence", "/health") else "POST"
            self.assertEqual(raw_https(SYNC_A, method, path, {} if method == "POST" else None), 404, path)

    def test_sync_routes_are_not_on_the_lan_port(self):
        for method, path in (("GET", "/sync/code"), ("GET", "/sync/ops"), ("POST", "/sync/pair"), ("POST", "/sync/connect")):
            code, _ = api.http(method, path, {} if method == "POST" else None, base=api.LAN)
            self.assertEqual(code, 404, path)


class SelectForPeer(unittest.TestCase):
    """selector.VIA: a server asks its paired peer to select memories, so two servers sharing one model box share one
    cached index (2026-09-16: two differently ordered indexes evicted each other on every switch). B signs, A selects."""

    def from_b(self, body):
        code = ("import json, sys\nfrom sync import transport\n"
                "p = next(p for p in transport.peers() if p['name'] == 'test-a')\n"
                "print(json.dumps(transport.call(p, 'POST', '/sync/select', json.loads(sys.argv[1]), timeout=40)))")
        r = subprocess.run(["docker", "exec", "-w", "/app", api.CONTAINER_B, "python", "-c", code, json.dumps(body)],
                           capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        return json.loads(r.stdout.strip().splitlines()[-1])

    def selector_ready(self):
        fake_llm.start()
        fake_llm.control(reset=True)
        ok = until(lambda: (lambda s: s["box_up"] and not s["breaker_open_for_s"])(api.get("/health", base=A)[1]["selector"]), 30)
        self.assertTrue(ok, "A's selector never came back")

    def test_a_signed_peer_gets_the_selection_from_this_servers_model(self):
        self.selector_ready()
        mid = record(A, f"Select for peer test {time.time()}", "the peer's session gets this one")
        fake_llm.control(mode="ids", ids=[mid[:8]])
        before = len(fake_llm.requests())
        out = self.from_b({"situation": "select for peer test task", "context": None, "limit": 3, "timeout": 20,
                           "kind": None, "purpose": "prompt"})
        self.assertEqual(out, {"ids": [mid[:8]]})
        sent = fake_llm.requests()[before:]
        self.assertTrue(any("TASK: select for peer test task" in r["messages"][1]["content"] for r in sent),
                        "A's own model call carried B's task")

    def test_unsigned_select_is_refused_and_it_is_not_on_the_lan_port(self):
        self.assertEqual(raw_https(SYNC_A, "POST", "/sync/select", {"situation": "x"}), 401)
        time.sleep(3.5)                              # one failure toward the address block; let it pass
        code, _ = api.http("POST", "/sync/select", {"situation": "x"}, base=api.LAN)
        self.assertEqual(code, 404)


class WrongCodes(unittest.TestCase):
    def test_wrong_codes_lock_pairing(self):
        time.sleep(3.5)
        good = api.get("/sync/code", base=B)[1]["code"]
        wrong = ("Z" if good[0] != "Z" else "Y") + good[1:]
        code, body = api.post("/sync/connect", {"url": URL_B, "my_url": URL_A, "code": wrong}, base=A, timeout=60)
        self.assertEqual(code, 400, body)
        code, body = api.post("/sync/connect", {"url": URL_B, "my_url": URL_A, "code": good}, base=A, timeout=60)
        self.assertEqual(code, 400, "a wrong guess burns the code shown at the time")
        refused = 2
        for _ in range(10):                          # the address block (also 5 failures) can interleave; wait it out
            code, body = api.get("/sync/code", base=B)
            if code == 423:
                break
            wrong = ("Q" if body["code"][0] != "Q" else "R") + body["code"][1:]
            _, r = api.post("/sync/connect", {"url": URL_B, "my_url": URL_A, "code": wrong}, base=A, timeout=60)
            if "HTTP 429" in r.get("error", ""):
                time.sleep(3.5)
            else:
                refused += 1
        self.assertEqual((code, refused), (423, 5), body)
        time.sleep(3.5)
        sid = record(A, f"Still syncing while pairing is locked {time.time()}", "rule")
        self.assertTrue(until(lambda: on_b(sid)), "an existing pairing keeps working during the lock")


if __name__ == "__main__":
    unittest.main()
