"""Identity, pairing and the connection to peers. No shared secrets between servers.

Each server has an Ed25519 identity key and a self-signed TLS certificate in its private data volume. To pair, one
machine shows a short code (valid 60 seconds, single use) and it is typed on the other; both sides prove knowledge of it
over HTTPS while exchanging public keys, with the TLS certificate each saw bound into the proof, so nobody in between
can take part. The proof key comes from the code through Argon2id (64 MiB, 3 passes), so a captured exchange cannot be
guessed offline within the code's minute: about 4.4 trillion codes at roughly 1,700 guesses a second on an RTX 4090. Wrong codes burn the code and lock pairing after a few. Afterwards every request is signed with the
sender's key (with a nonce; replays refused) and the peer's certificate is pinned.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import secrets
import ssl
import threading
import time
from urllib.parse import urlparse

from . import engine

TLS_DIR = os.environ.get("LESSONS_TLS_DIR", "/data/tls")
CODE_TTL = float(os.environ.get("LESSONS_PAIR_CODE_TTL_S", "60"))
MAX_FAILS = int(os.environ.get("LESSONS_PAIR_MAX_FAILS", "5"))
LOCK_WINDOW_S = float(os.environ.get("LESSONS_PAIR_LOCK_S", "600"))
# Argon2id (RFC 9106) for the code: memory-hard, so a GPU cannot run thousands of guesses side by side the way it does
# with PBKDF2 (300,000 PBKDF2-SHA256 rounds until 2026-10-01: ~29,500 guesses/s on an RTX 4090 against ~1,700 here).
KDF_MEMORY_KIB = int(os.environ.get("LESSONS_PAIR_KDF_MEMORY_KIB", str(64 * 1024)))
KDF_PASSES = int(os.environ.get("LESSONS_PAIR_KDF_PASSES", "3"))
CODE_LEN, CODE_MAX_SPECIAL = 7, 3
MAX_SKEW_S = 300
# Sync is off unless the user asked for a second machine (docs/two-servers.md). Off: no sync listener, no pairing, no
# outgoing sync, and docker-compose publishes no sync port, so a single-computer install has nothing reachable from
# outside the machine. Writes are still recorded (memory_sync.SyncedMemory), so turning it on later catches up.
ENABLED = os.environ.get("LESSONS_SYNC", "off").strip().lower() in ("on", "1", "true", "yes")
CODE_ALNUM = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz"     # no 0 O o 1 I l
CODE_SPECIAL = "#$%*+=?@"

_mu = threading.RLock()
_seen_sigs: dict[str, float] = {}
_code = {"value": None, "until": 0.0}
_fails: list[float] = []
_locked_until = [0.0]


class PinError(Exception):
    pass


class AuthError(Exception):
    pass


# ---- identity ------------------------------------------------------------------
def ensure_identity() -> dict:
    """{"node", "pubkey" (Ed25519 raw, b64), "fingerprint" (sha256 of the TLS cert), "cert", "key"}; made once."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    from cryptography.x509.oid import NameOID
    import datetime as dt
    os.makedirs(TLS_DIR, mode=0o700, exist_ok=True)
    cert_p, key_p, id_p = (os.path.join(TLS_DIR, n) for n in ("cert.pem", "key.pem", "identity.pem"))

    def write_private(path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    if not os.path.exists(id_p):
        write_private(id_p, ed25519.Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    if not (os.path.exists(cert_p) and os.path.exists(key_p)):
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"lessons-{engine.NODE}")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=3650)).sign(key, hashes.SHA256()))
        write_private(key_p, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        with open(cert_p, "wb") as fh:
            fh.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(id_p, "rb") as fh:
        priv = serialization.load_pem_private_key(fh.read(), password=None)
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    with open(cert_p, "rb") as fh:
        der = ssl.PEM_cert_to_DER_cert(fh.read().decode())
    return {"node": engine.NODE, "pubkey": base64.b64encode(pub).decode(), "fingerprint": hashlib.sha256(der).hexdigest(),
            "cert": cert_p, "key": key_p, "_priv": priv}


# ---- pairing code: shown on one machine, typed on the other --------------------------------
def new_code() -> str:
    """7 characters: letters and digits without look-alikes, and at most 3 specials (they are slower to type). Drawn
    uniformly from all such codes (about 4.4 trillion) by redrawing the rare one with more specials."""
    while True:
        code = "".join(secrets.choice(CODE_ALNUM + CODE_SPECIAL) for _ in range(CODE_LEN))
        if sum(c in CODE_SPECIAL for c in code) <= CODE_MAX_SPECIAL:
            return code


def current_code() -> dict:
    """The code to type on the other machine and how long it lasts. A fresh one every CODE_TTL seconds."""
    with _mu:
        if time.time() < _locked_until[0]:
            raise ValueError(f"pairing is locked for {int(_locked_until[0] - time.time())}s after repeated wrong codes")
        if not _code["value"] or time.time() >= _code["until"]:
            _code.update(value=new_code(), until=time.time() + CODE_TTL)
        return {"code": _code["value"], "expires_in_s": max(1, int(_code["until"] - time.time())), "node": engine.NODE}


def _proof_key(code: str, salt: str) -> bytes:
    # slow and memory-hard on purpose: a captured exchange cannot be brute-forced offline in any useful time
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    return Argon2id(salt=salt.encode(), length=32, iterations=KDF_PASSES, lanes=1,
                    memory_cost=KDF_MEMORY_KIB).derive(code.encode())


def _proof(key: bytes, label: str, parts: list[str]) -> str:
    return hmac.new(key, "|".join([label] + parts).encode(), hashlib.sha256).hexdigest()


def _transcript(req: dict) -> list[str]:
    return [req["name"], req["url"], req["pubkey"], req["fingerprint"], req["nonce"], req["peer_fingerprint"]]


def _clean_name(name: str) -> str:
    if not (isinstance(name, str) and 0 < len(name) <= 40 and all(c.isalnum() or c in "-_." for c in name)):
        raise ValueError("node name: 1-40 letters, digits, - _ .")
    if name == engine.NODE:
        raise ValueError("the peer has this server's own name; give each server its own LESSONS_DEVICE_NAME")
    return name


def _https_url(url: str) -> str:
    u = urlparse(url or "")
    if u.scheme != "https" or not u.hostname or not u.port:
        raise ValueError("url must be https://host:port")
    return f"https://{u.hostname}:{u.port}"


def _add_link(name: str, url: str, pubkey: str, fingerprint: str) -> None:
    engine.db().execute("INSERT INTO peer_links(name, url, pubkey, fingerprint, added_at) VALUES(?,?,?,?,?) ON CONFLICT(name) "
                        "DO UPDATE SET url=excluded.url, pubkey=excluded.pubkey, fingerprint=excluded.fingerprint, "
                        "added_at=excluded.added_at", (name, url, pubkey, fingerprint, time.time()))


def accept_pairing(req: dict) -> dict:
    """The machine showing the code. Refuses and burns the code on any failure; locks after MAX_FAILS."""
    with _mu:
        now = time.time()
        if now < _locked_until[0]:
            raise AuthError("pairing is locked after repeated wrong codes; try again later")
        me = ensure_identity()
        try:
            name, url = _clean_name(req.get("name")), _https_url(req.get("url"))
            for k in ("pubkey", "fingerprint", "nonce", "peer_fingerprint", "proof"):
                if not isinstance(req.get(k), str):
                    raise ValueError(f"missing {k}")
            if len(base64.b64decode(req["pubkey"])) != 32 or len(req["fingerprint"]) != 64 or len(req["nonce"]) < 32:
                raise ValueError("bad key material")
            if not secrets.compare_digest(req["peer_fingerprint"], me["fingerprint"]):
                raise AuthError("the other side saw a different certificate (someone in between?)")
            code = _code["value"]
            if not code or now >= _code["until"]:
                raise AuthError("no valid pairing code (show a fresh one and retry within 60 seconds)")
            key = _proof_key(code, req["nonce"] + me["fingerprint"])
            if not secrets.compare_digest(_proof(key, "initiator", _transcript(req)), req["proof"]):
                raise AuthError("wrong pairing code")
        except (AuthError, ValueError):
            _fails[:] = [t for t in _fails if now - t < LOCK_WINDOW_S] + [now]
            _code.update(value=None, until=0.0)                  # every failure burns the code
            if len(_fails) >= MAX_FAILS:
                _locked_until[0], _fails[:] = now + LOCK_WINDOW_S, []
            raise
        _code.update(value=None, until=0.0)                      # single use
        _fails.clear()
        _add_link(name, url, req["pubkey"], req["fingerprint"])
        reply = {"name": engine.NODE, "pubkey": me["pubkey"], "fingerprint": me["fingerprint"]}
        reply["proof"] = _proof(key, "responder", _transcript(req) + [reply["name"], reply["pubkey"]])
    engine.changed.set()
    return reply


def pair_with(peer_url: str, my_url: str, code: str, post) -> dict:
    """The machine where the code is typed. post(url, path, body) -> (json, certificate fingerprint seen)."""
    peer_url, my_url = _https_url(peer_url), _https_url(my_url)
    me = ensure_identity()
    _, seen_fp = post(peer_url, "/sync/pair/hello", {})
    req = {"name": engine.NODE, "url": my_url, "pubkey": me["pubkey"], "fingerprint": me["fingerprint"],
           "nonce": secrets.token_hex(32), "peer_fingerprint": seen_fp}
    key = _proof_key(code.strip(), req["nonce"] + seen_fp)
    req["proof"] = _proof(key, "initiator", _transcript(req))
    reply, seen2 = post(peer_url, "/sync/pair", req)
    if seen2 != seen_fp or reply.get("fingerprint") != seen_fp:
        raise PinError("the other server's certificate changed during pairing")
    if not secrets.compare_digest(_proof(key, "responder", _transcript(req) + [reply.get("name", ""), reply.get("pubkey", "")]),
                                  reply.get("proof", "")):
        raise AuthError("the other server could not prove it knows the code")
    name = _clean_name(reply["name"])
    _add_link(name, peer_url, reply["pubkey"], seen_fp)
    engine.changed.set()
    return {"peer": name, "url": peer_url}


def remove_peer(name: str) -> bool:
    with _mu:
        a = engine.db().execute("DELETE FROM peer_links WHERE name=?", (name,)).rowcount
        engine.db().execute("DELETE FROM peers WHERE name=?", (name,))
    return bool(a)


def peers() -> list[dict]:
    rows = engine.db().execute("SELECT name, url, pubkey, fingerprint, added_at FROM peer_links ORDER BY name").fetchall()
    return [{"name": r[0], "url": r[1], "pubkey": r[2], "fingerprint": r[3], "added_at": r[4]} for r in rows]


# ---- signed requests ---------------------------------------------------------------
def _message(method: str, path: str, ts: str, nonce: str, body: bytes) -> bytes:
    return "\n".join([method.upper(), path, ts, nonce, hashlib.sha256(body).hexdigest()]).encode()


def sign_headers(method: str, path: str, body: bytes) -> dict:
    me = ensure_identity()
    ts = str(int(time.time()))
    # Ed25519 is deterministic: without a nonce two identical requests in one second would look like a replay
    nonce = secrets.token_hex(12)
    sig = me["_priv"].sign(_message(method, path, ts, nonce, body))
    return {"X-Lessons-Node": engine.NODE, "X-Lessons-Time": ts, "X-Lessons-Nonce": nonce,
            "X-Lessons-Signature": base64.b64encode(sig).decode()}


def verify_request(method: str, path: str, headers: dict, body: bytes) -> str:
    """The paired peer that signed this request, or AuthError. Checks the key, the clock window and replays."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    node, ts, sig = headers.get("x-lessons-node"), headers.get("x-lessons-time") or "", headers.get("x-lessons-signature") or ""
    nonce = headers.get("x-lessons-nonce") or ""
    peer = next((p for p in peers() if p["name"] == node), None)
    if not peer:
        raise AuthError("not a paired peer")
    try:
        if not 16 <= len(nonce) <= 64:
            raise ValueError("missing nonce")
        if abs(time.time() - int(ts)) > MAX_SKEW_S:
            raise AuthError("request time outside the allowed window")
        Ed25519PublicKey.from_public_bytes(base64.b64decode(peer["pubkey"])).verify(
            base64.b64decode(sig), _message(method, path, ts, nonce, body))
    except (ValueError, InvalidSignature):
        raise AuthError("bad signature") from None
    with _mu:
        now = time.time()
        for k in [k for k, t in _seen_sigs.items() if now - t > 2 * MAX_SKEW_S]:
            del _seen_sigs[k]
        if sig in _seen_sigs:
            raise AuthError("replayed request")
        _seen_sigs[sig] = now
    return node


def https(url: str, fingerprint: str | None, method: str, path: str, body: dict | None = None, sign: bool = True,
          timeout: float = 30) -> tuple[dict, str]:
    """HTTPS to a peer. With a fingerprint, nothing is sent unless the certificate matches it. Returns (json, seen fp)."""
    u = urlparse(url)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # trust comes from the pinned fingerprint, not from a CA
    conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=timeout, context=ctx)
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        seen = hashlib.sha256(der).hexdigest() if der else ""
        if fingerprint is not None and not secrets.compare_digest(seen, fingerprint):
            raise PinError(f"certificate of {u.hostname}:{u.port} does not match the pinned fingerprint")
        data = json.dumps(body).encode() if body is not None else b""
        headers = {"Content-Type": "application/json"}
        if sign:
            headers.update(sign_headers(method, path, data))
        conn.request(method, path, body=data if body is not None else None, headers=headers)
        r = conn.getresponse()
        raw = r.read().decode()
        if r.status >= 400:
            raise RuntimeError(f"{method} {path} -> HTTP {r.status}: {raw[:200]}")
        return (json.loads(raw) if raw else {}), seen
    finally:
        conn.close()


def call(peer: dict, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    return https(peer["url"], peer["fingerprint"], method, path, body, sign=True, timeout=timeout)[0]
