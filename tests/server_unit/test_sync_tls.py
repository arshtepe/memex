"""sync/transport.py: identity, pairing code and signed, pinned transport. Runs in the test container: keys and
certificates need `cryptography`.

Two servers are simulated in one process by importing the sync package once per server, each with its own node name,
database and key directory. Argon2id memory is lowered for speed; the protocol is the same.
"""
from __future__ import annotations

import importlib
import json
import os
import ssl
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = "/app" if os.path.exists("/app/server.py") else os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)


def node(name: str):
    """A separate copy of sync.transport (and the engine it is bound to) for one simulated server."""
    d = tempfile.mkdtemp(prefix=f"lessons-{name}-")
    os.environ.update({"LESSONS_SYNC_DB": os.path.join(d, "sync.sqlite"), "LESSONS_TLS_DIR": os.path.join(d, "tls"),
                       "LESSONS_NODE_ID": name, "LESSONS_PAIR_KDF_MEMORY_KIB": "64"})
    ours = lambda k: k == "sync" or k.startswith("sync.")  # noqa: E731
    saved = {k: sys.modules.pop(k) for k in list(sys.modules) if ours(k)}
    try:
        return importlib.import_module("sync.transport")
    finally:
        for k in [k for k in sys.modules if ours(k)]:
            del sys.modules[k]
        sys.modules.update(saved)


def wire(responder, cert_seen=None):
    """A transport to `responder` that calls its functions directly, reporting its certificate as seen (or another)."""
    def post(url, path, body):
        fp = cert_seen or responder.ensure_identity()["fingerprint"]
        if path == "/sync/pair/hello":
            return {}, fp
        if path == "/sync/pair":
            return responder.accept_pairing(body), fp
        raise AssertionError(path)
    return post


MAC_URL, PC_URL = "https://10.0.0.1:8767", "https://10.0.0.2:8767"


class Code(unittest.TestCase):
    def setUp(self):
        self.mac = node("mac")

    def test_shape_seven_characters_at_most_three_specials(self):
        specials = set()
        for _ in range(2000):
            c = self.mac.new_code()
            self.assertEqual(len(c), 7)
            n = sum(ch in self.mac.CODE_SPECIAL for ch in c)
            self.assertLessEqual(n, 3, c)
            specials.add(n)
            self.assertTrue(all(ch in self.mac.CODE_ALNUM + self.mac.CODE_SPECIAL for ch in c))
            self.assertFalse(set(c) & set("0Oo1Il"), c)
        self.assertTrue({0, 1, 2} <= specials, "specials are optional and can repeat")

    def test_the_code_key_is_argon2id(self):
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
        want = Argon2id(salt=b"n" * 64 + b"f" * 64, length=32, iterations=3, lanes=1, memory_cost=64).derive(b"k7#Qm2x")
        self.assertEqual(self.mac._proof_key("k7#Qm2x", "n" * 64 + "f" * 64), want)
        self.assertEqual((self.mac.KDF_PASSES, self.mac.KDF_MEMORY_KIB), (3, 64), "the test lowers only the memory")

    def test_code_is_stable_within_its_minute_then_rotates(self):
        a = self.mac.current_code()
        self.assertEqual(self.mac.current_code()["code"], a["code"])
        self.assertLessEqual(a["expires_in_s"], 60)
        self.mac._code["until"] = time.time() - 1
        self.assertNotEqual(self.mac.current_code()["code"], a["code"])


class Pairing(unittest.TestCase):
    def setUp(self):
        self.mac, self.pc = node("mac"), node("pc")

    def pair(self, code=None, cert_seen=None):
        return self.pc.pair_with(MAC_URL, PC_URL, code or self.mac.current_code()["code"], wire(self.mac, cert_seen))

    def test_the_right_code_pairs_both_sides_in_one_exchange(self):
        out = self.pair()
        self.assertEqual(out["peer"], "mac")
        mac_peer, pc_peer = self.mac.peers()[0], self.pc.peers()[0]
        self.assertEqual((mac_peer["name"], mac_peer["pubkey"], mac_peer["url"]), ("pc", self.pc.ensure_identity()["pubkey"], PC_URL))
        self.assertEqual((pc_peer["name"], pc_peer["fingerprint"]), ("mac", self.mac.ensure_identity()["fingerprint"]))

    def test_the_code_works_once(self):
        code = self.mac.current_code()["code"]
        self.pair(code)
        with self.assertRaises(self.mac.AuthError):
            self.pc.pair_with(MAC_URL, PC_URL, code, wire(self.mac))

    def test_a_wrong_code_pairs_nothing_and_burns_the_code(self):
        good = self.mac.current_code()["code"]
        with self.assertRaises(self.mac.AuthError):
            self.pair(code="Zz9#Kq")
        self.assertEqual((self.mac.peers(), self.pc.peers()), ([], []))
        with self.assertRaises(self.mac.AuthError):
            self.pair(code=good)                                  # the old right code is gone too

    def test_an_expired_code_is_refused(self):
        code = self.mac.current_code()["code"]
        self.mac._code["until"] = time.time() - 1
        with self.assertRaises(self.mac.AuthError):
            self.pair(code=code)

    def test_five_failures_lock_pairing_even_for_the_right_code(self):
        for _ in range(5):
            with self.assertRaises(Exception):
                self.pair(code="Wr0ng#")
        with self.assertRaises(ValueError):
            self.mac.current_code()                              # no code is even shown while locked
        self.mac._locked_until[0] = 0.0
        self.pair()                                              # after the lock, pairing works again

    def test_someone_in_between_with_another_certificate_is_refused(self):
        mallory = node("mallory")
        with self.assertRaises(self.mac.AuthError):
            self.pair(cert_seen=mallory.ensure_identity()["fingerprint"])
        self.assertEqual(self.mac.peers(), [])

    def test_a_responder_that_does_not_know_the_code_is_detected(self):
        fake = node("fake")
        fake.current_code()                                      # a different code on the impostor

        def post(url, path, body):
            fp = fake.ensure_identity()["fingerprint"]
            return ({}, fp) if path == "/sync/pair/hello" else (
                {"name": "fake", "pubkey": fake.ensure_identity()["pubkey"], "fingerprint": fp, "proof": "0" * 64}, fp)

        with self.assertRaises(self.pc.AuthError):
            self.pc.pair_with(MAC_URL, PC_URL, self.mac.current_code()["code"], post)
        self.assertEqual(self.pc.peers(), [])


class Signatures(unittest.TestCase):
    def setUp(self):
        self.mac, self.pc = node("mac"), node("pc")
        self.pc.pair_with(MAC_URL, PC_URL, self.mac.current_code()["code"], wire(self.mac))

    @staticmethod
    def lower(h):
        return {k.lower(): v for k, v in h.items()}

    def test_a_signed_request_verifies_once(self):
        body = b'{"ops": []}'
        h = self.lower(self.pc.sign_headers("POST", "/sync/ops", body))
        self.assertEqual(self.mac.verify_request("POST", "/sync/ops", h, body), "pc")
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("POST", "/sync/ops", h, body)

    def test_a_replay_in_another_base64_spelling_is_still_a_replay(self):
        body = b'{"ops": []}'
        h = self.lower(self.pc.sign_headers("POST", "/sync/ops", body))
        self.assertEqual(self.mac.verify_request("POST", "/sync/ops", h, body), "pc")
        sig, alphabet = h["x-lessons-signature"], "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        # the last data character of a 64-byte value carries 4 unused bits: flipping one spells the same bytes
        other = sig[:85] + alphabet[alphabet.index(sig[85]) ^ 1] + sig[86:]
        self.assertNotEqual(other, sig)
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("POST", "/sync/ops", dict(h, **{"x-lessons-signature": other}), body)
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("POST", "/sync/ops", dict(h, **{"x-lessons-signature": sig + "!"}), body)

    def test_the_replay_cache_is_capped(self):
        self.mac._seen_sigs.clear()
        old = self.mac.MAX_SEEN_SIGS
        self.mac.MAX_SEEN_SIGS = 3
        try:
            for _ in range(5):
                h = self.lower(self.pc.sign_headers("GET", "/sync/ops?after=0", b""))
                self.mac.verify_request("GET", "/sync/ops?after=0", h, b"")
            self.assertEqual(len(self.mac._seen_sigs), 3)
        finally:
            self.mac.MAX_SEEN_SIGS = old

    def test_identical_requests_in_the_same_second_both_verify(self):
        # 2026-09-14: the worker and /sync/now sent the same GET in one second; a deterministic signature was
        # taken for a replay, and the refusals counted toward blocking the peer's address
        a, b = (self.lower(self.pc.sign_headers("GET", "/sync/ops?after=0", b"")) for _ in range(2))
        self.assertEqual((self.mac.verify_request("GET", "/sync/ops?after=0", a, b""),
                          self.mac.verify_request("GET", "/sync/ops?after=0", b, b"")), ("pc", "pc"))

    def test_tampering_unpaired_stale_and_removed_are_refused(self):
        body = b'{"ops": []}'
        h = self.lower(self.pc.sign_headers("POST", "/sync/ops", body))
        for method, path, b in (("POST", "/sync/ops", b'{"ops": [1]}'), ("GET", "/sync/ops", body)):
            with self.assertRaises(self.mac.AuthError):
                self.mac.verify_request(method, path, dict(h), b)
        stranger = node("stranger")
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("GET", "/sync/ops", self.lower(stranger.sign_headers("GET", "/sync/ops", b"")), b"")
        stale = self.lower(self.pc.sign_headers("GET", "/sync/ops", b""))
        stale["x-lessons-time"] = str(int(time.time()) - 3600)
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("GET", "/sync/ops", stale, b"")
        self.mac.remove_peer("pc")
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("GET", "/sync/ops", self.lower(self.pc.sign_headers("GET", "/sync/ops", b"")), b"")


class RouteLimits(unittest.TestCase):
    """sync/routes.py reads bodies on the network-facing port before their signature is checked."""

    @staticmethod
    def request(chunks, length=None):
        class R:
            headers = {} if length is None else {"content-length": str(length)}

            async def stream(self):
                for c in chunks:
                    yield c
        return R()

    def test_bodies_are_capped_by_declared_and_actual_size(self):
        import asyncio
        from sync import routes
        self.assertEqual(asyncio.run(routes.read_capped(self.request([b"ab", b"cd"], 4), 8)), b"abcd")
        for req in (self.request([b"x"], 9), self.request([b"x" * 5, b"x" * 5]), self.request([b"x"], "nan")):
            with self.assertRaises(routes.TooLarge):
                asyncio.run(routes.read_capped(req, 8))

    def test_ops_paging_is_clamped(self):
        from sync import routes
        self.assertEqual(routes.ops_window(None, None), (0, 500))
        self.assertEqual(routes.ops_window("-5", "-1"), (0, 1), "LIMIT -1 would mean everything")
        self.assertEqual(routes.ops_window("10", "100000"), (10, 500))
        with self.assertRaises(ValueError):
            routes.ops_window("x", "1")


class PinnedTransport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = node("srv")
        ident = cls.srv.ensure_identity()
        cls.fp, cls.seen = ident["fingerprint"], []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                cls.seen.append(self.headers.get("X-Lessons-Signature"))
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.httpd = HTTPServer(("127.0.0.1", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(ident["cert"], ident["key"])
        cls.httpd.socket = ctx.wrap_socket(cls.httpd.socket, server_side=True)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"https://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.client = node("client")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_matching_fingerprint_goes_through_signed(self):
        r, seen = self.client.https(self.url, self.fp, "GET", "/x")
        self.assertEqual((r, seen), ({"ok": True}, self.fp))
        self.assertTrue(self.seen[-1])

    def test_wrong_fingerprint_sends_nothing(self):
        before = len(self.seen)
        with self.assertRaises(self.client.PinError):
            self.client.https(self.url, "0" * 64, "GET", "/x")
        self.assertEqual(len(self.seen), before)


class PostQuantum(unittest.TestCase):
    """ML-DSA keys swapped over the paired channel; afterwards a request without a valid ML-DSA signature is refused."""
    def setUp(self):
        self.mac, self.pc = node("mac"), node("pc")
        self.pc.pair_with(MAC_URL, PC_URL, self.mac.current_code()["code"], wire(self.mac))

    @staticmethod
    def lower(h):
        return {k.lower(): v for k, v in h.items()}

    def test_announcements_are_stored_once_on_both_sides(self):
        self.assertTrue(self.mac.store_announcement("pc", self.pc.announcement()))
        self.assertFalse(self.mac.store_announcement("pc", self.pc.announcement()), "the same key again is a no-op")
        self.assertTrue(self.pc.store_announcement("mac", self.mac.announcement()))
        me = self.pc.ensure_identity()
        self.assertEqual((self.mac.peers()[0]["pq_pubkey"], self.mac.peers()[0]["pq_fingerprint"]),
                         (me["pq_pubkey"], me["pq_fingerprint"]))

    def test_a_peer_on_older_code_still_verifies_without_the_ml_dsa_signature(self):
        h = self.lower(self.pc.sign_headers("GET", "/sync/ops", b""))
        del h["x-lessons-pq-signature"]
        self.assertEqual(self.mac.verify_request("GET", "/sync/ops", h, b""), "pc")

    def test_after_the_swap_the_ml_dsa_signature_is_required_and_checked(self):
        self.mac.store_announcement("pc", self.pc.announcement())
        good = self.lower(self.pc.sign_headers("GET", "/sync/ops", b""))
        self.assertEqual(self.mac.verify_request("GET", "/sync/ops", good, b""), "pc")
        missing = self.lower(self.pc.sign_headers("GET", "/sync/ops", b""))
        del missing["x-lessons-pq-signature"]
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("GET", "/sync/ops", missing, b"")
        swapped = self.lower(self.pc.sign_headers("GET", "/sync/ops", b""))
        swapped["x-lessons-pq-signature"] = good["x-lessons-pq-signature"]   # valid ML-DSA, other request
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("GET", "/sync/ops", swapped, b"")

    def test_an_announcement_proof_cannot_serve_as_a_request_signature(self):
        # both are ML-DSA signatures by the same key; the prefixes keep one from passing as the other
        self.mac.store_announcement("pc", self.pc.announcement())
        h = self.lower(self.pc.sign_headers("GET", "/sync/ops", b""))
        h["x-lessons-pq-signature"] = self.pc.announcement()["proof"]
        with self.assertRaises(self.mac.AuthError):
            self.mac.verify_request("GET", "/sync/ops", h, b"")

    def test_a_different_key_later_is_refused(self):
        self.mac.store_announcement("pc", self.pc.announcement())
        impostor = node("pc")                                    # same name, new keys
        with self.assertRaises(self.mac.AuthError):
            self.mac.store_announcement("pc", impostor.announcement())
        self.assertEqual(self.mac.peers()[0]["pq_pubkey"], self.pc.ensure_identity()["pq_pubkey"])

    def test_forged_or_foreign_announcements_are_refused(self):
        a = self.pc.announcement()
        a["pq_fingerprint"] = "0" * 64                            # proof no longer matches
        with self.assertRaises(self.mac.AuthError):
            self.mac.store_announcement("pc", a)
        with self.assertRaises(self.mac.AuthError):
            self.mac.store_announcement("pc", node("stranger").announcement())   # proof names another node
        with self.assertRaises(self.mac.AuthError):
            self.mac.store_announcement("stranger", node("stranger").announcement())  # not paired
        self.assertIsNone(self.mac.peers()[0]["pq_pubkey"])


class PostQuantumTransport(unittest.TestCase):
    """The sync port's TLS: PQ_SNI gets the ML-DSA certificate, anything else the classic one."""
    @classmethod
    def setUpClass(cls):
        cls.srv = node("srv")
        cls.ident = cls.srv.ensure_identity()
        cls.old_peer = [False]

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply(200, {"ok": True})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if cls.old_peer[0]:
                    return self.reply(404, {"error": "not found"})
                self.reply(200, cls.srv.announcement())

        cls.httpd = HTTPServer(("127.0.0.1", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cls.ident["cert"], cls.ident["key"])
        ctx.sni_callback = cls.srv.sni_callback(cls.ident)
        cls.httpd.socket = ctx.wrap_socket(cls.httpd.socket, server_side=True)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"https://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.client = node("client")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_pq_server_name_gets_the_ml_dsa_certificate(self):
        r, seen = self.client.https(self.url, self.ident["pq_fingerprint"], "GET", "/x", sni=self.client.PQ_SNI)
        self.assertEqual((r, seen), ({"ok": True}, self.ident["pq_fingerprint"]))

    def test_a_client_on_older_code_still_gets_the_classic_certificate(self):
        _, seen = self.client.https(self.url, self.ident["fingerprint"], "GET", "/x")
        self.assertEqual(seen, self.ident["fingerprint"])

    def test_no_downgrade_once_the_ml_dsa_certificate_is_pinned(self):
        peer = {"name": "srv", "url": self.url, "fingerprint": self.ident["fingerprint"],
                "pq_fingerprint": self.ident["pq_fingerprint"]}
        self.assertEqual(self.client.call(peer, "GET", "/x"), {"ok": True})
        with self.assertRaises(self.client.PinError):            # the classic certificate does not pass the ML-DSA pin
            self.client.https(self.url, self.ident["pq_fingerprint"], "GET", "/x")

    def test_upgrade_stores_the_reply_and_skips_a_peer_on_older_code(self):
        self.client.engine.db().execute("INSERT OR REPLACE INTO peer_links(name, url, pubkey, fingerprint, added_at) "
                                        "VALUES('srv', ?, ?, ?, 0)", (self.url, self.ident["pubkey"], self.ident["fingerprint"]))
        peer = next(p for p in self.client.peers() if p["name"] == "srv")
        self.old_peer[0] = True
        self.assertFalse(self.client.upgrade(peer))
        self.assertIsNone(next(p for p in self.client.peers() if p["name"] == "srv")["pq_pubkey"])
        self.old_peer[0] = False
        self.assertTrue(self.client.upgrade(peer))
        self.assertEqual(next(p for p in self.client.peers() if p["name"] == "srv")["pq_fingerprint"],
                         self.ident["pq_fingerprint"])


if __name__ == "__main__":
    unittest.main()
