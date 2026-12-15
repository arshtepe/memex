"""Identity, pairing and the connection to peers. No shared secrets between servers.

Each server has an Ed25519 identity key and a self-signed TLS certificate in its private data volume. To pair, one
machine shows a short code (valid 60 seconds, single use) and it is typed on the other; both sides prove knowledge of it
over HTTPS while exchanging public keys, with the TLS certificate each saw bound into the proof, so nobody in between
can take part. The proof key comes from the code through Argon2id (64 MiB, 3 passes), so a captured exchange cannot be
guessed offline within the code's minute: about 4.4 trillion codes at roughly 1,700 guesses a second on a high-end GPU. Wrong codes burn the code and lock pairing after a few. Afterwards every request is signed with the
sender's key (with a nonce; replays refused) and the peer's certificate is pinned.

Post-quantum (2026-12-12): each server also has an ML-DSA-65 identity key and an ML-DSA-65 TLS certificate. Every request
carries an ML-DSA signature next to the Ed25519 one. Two paired servers that both run this code swap their ML-DSA keys
once over the already-authenticated channel (POST /sync/pq); from then on each requires the other's ML-DSA signature
on every request, and connects with the server name PQ_SNI, which makes the other side present its ML-DSA certificate
(pinned like the classic one). A peer on older code never announces, so it keeps the classic path and keeps working.
Key exchange is already hybrid ML-KEM (X25519MLKEM768, OpenSSL 3.5 default). A stored ML-DSA key is never replaced:
changing it takes removing the peer and pairing again.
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
# with PBKDF2 (300,000 PBKDF2-SHA256 rounds until 2026-10-01: ~29,500 guesses/s on a high-end GPU against ~1,700 here).
KDF_MEMORY_KIB = int(os.environ.get("LESSONS_PAIR_KDF_MEMORY_KIB", str(64 * 1024)))
KDF_PASSES = int(os.environ.get("LESSONS_PAIR_KDF_PASSES", "3"))
CODE_LEN, CODE_MAX_SPECIAL = 7, 3
MAX_SKEW_S = 300
# The server name a client sends to get the ML-DSA certificate. Older clients send the peer's host or nothing.
PQ_SNI = "memex-pq.invalid"
# Every ML-DSA signature starts with what it is for, so one can never be passed off as the other.
REQ_PREFIX, ANNOUNCE_PREFIX = b"memex-sync request mldsa65\n", b"memex-sync announce mldsa65\n"
PQ_PUB_LEN, PQ_SIG_LEN = 1952, 3309                                   # ML-DSA-65 (FIPS 204)
# Sync is off unless the user asked for a second machine (docs/two-servers.md). Off: no sync listener, no pairing, no
# outgoing sync, and docker-compose publishes no sync port, so a single-computer install has nothing reachable from
# outside the machine. Writes are still recorded (memory_sync.SyncedMemory), so turning it on later catches up.
ENABLED = os.environ.get("LESSONS_SYNC", "off").strip().lower() in ("on", "1", "true", "yes")
CODE_ALNUM = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz"     # no 0 O o 1 I l
CODE_SPECIAL = "#$%*+=?@"

_mu = threading.RLock()
_seen_sigs: dict[bytes, float] = {}
MAX_SEEN_SIGS = 20_000                 # replay cache entries; past this the oldest go first
NONCE_MIN, NONCE_MAX = 32, 128         # pairing nonce, characters
_code = {"value": None, "until": 0.0}
_fails: list[float] = []
_locked_until = [0.0]


class PinError(Exception):
    pass


class AuthError(Exception):
    pass


# ---- identity ------------------------------------------------------------------
def ensure_identity() -> dict:
    """{"node", "pubkey" (Ed25519 raw, b64), "fingerprint" (sha256 of the TLS cert), "cert", "key",
    "pq_pubkey" (ML-DSA-65 raw, b64), "pq_fingerprint", "pq_cert", "pq_key"}; each key is made once."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, mldsa
    from cryptography.x509.oid import NameOID
    import datetime as dt
    os.makedirs(TLS_DIR, mode=0o700, exist_ok=True)
    cert_p, key_p, id_p, pq_id_p, pq_cert_p, pq_key_p = (os.path.join(TLS_DIR, n) for n in (
        "cert.pem", "key.pem", "identity.pem", "identity-mldsa.pem", "cert-mldsa.pem", "key-mldsa.pem"))

    def write_private(path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    def pem(key):
        return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())

    def self_signed(key, cert_path, key_path, algorithm):
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"lessons-{engine.NODE}")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=3650)).sign(key, algorithm))
        write_private(key_path, pem(key))
        with open(cert_path, "wb") as fh:
            fh.write(cert.public_bytes(serialization.Encoding.PEM))

    def fingerprint(cert_path):
        with open(cert_path, "rb") as fh:
            return hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read().decode())).hexdigest()

    def load(path):
        with open(path, "rb") as fh:
            return serialization.load_pem_private_key(fh.read(), password=None)

    if not os.path.exists(id_p):
        write_private(id_p, pem(ed25519.Ed25519PrivateKey.generate()))
    if not (os.path.exists(cert_p) and os.path.exists(key_p)):
        self_signed(ec.generate_private_key(ec.SECP256R1()), cert_p, key_p, hashes.SHA256())
    if not os.path.exists(pq_id_p):
        write_private(pq_id_p, pem(mldsa.MLDSA65PrivateKey.generate()))
    if not (os.path.exists(pq_cert_p) and os.path.exists(pq_key_p)):
        self_signed(mldsa.MLDSA65PrivateKey.generate(), pq_cert_p, pq_key_p, None)   # ML-DSA signs without a separate hash
    priv, pq_priv = load(id_p), load(pq_id_p)
    raw = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"node": engine.NODE, "pubkey": base64.b64encode(priv.public_key().public_bytes(*raw)).decode(),
            "fingerprint": fingerprint(cert_p), "cert": cert_p, "key": key_p, "_priv": priv,
            "pq_pubkey": base64.b64encode(pq_priv.public_key().public_bytes(*raw)).decode(),
            "pq_fingerprint": fingerprint(pq_cert_p), "pq_cert": pq_cert_p, "pq_key": pq_key_p, "_pq_priv": pq_priv}


def sni_callback(ident: dict):
    """For the sync port's TLS context: a client that asks for PQ_SNI gets the ML-DSA certificate, anyone else the
    classic one (older peers pin that). TLS 1.3 only on the ML-DSA side, the only version that can carry it."""
    pq = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    pq.minimum_version = ssl.TLSVersion.TLSv1_3
    pq.load_cert_chain(ident["pq_cert"], ident["pq_key"])

    def cb(sslobj, server_name, _ctx):
        if server_name == PQ_SNI:
            sslobj.context = pq
        return None
    return cb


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
    with engine.lock:
        engine.db().execute("INSERT INTO peer_links(name, url, pubkey, fingerprint, added_at) VALUES(?,?,?,?,?) ON CONFLICT(name) "
                            "DO UPDATE SET url=excluded.url, pubkey=excluded.pubkey, fingerprint=excluded.fingerprint, "
                            "added_at=excluded.added_at", (name, url, pubkey, fingerprint, time.time()))


def _pairing_shape(req) -> tuple[str, str]:
    """(name, url) of a well-formed pairing request, else ValueError. Cheap: no key derivation, no state."""
    if not isinstance(req, dict):
        raise ValueError("not a pairing request")
    name, url = _clean_name(req.get("name")), _https_url(req.get("url"))
    for k in ("pubkey", "fingerprint", "nonce", "peer_fingerprint", "proof"):
        if not isinstance(req.get(k), str):
            raise ValueError(f"missing {k}")
    hexdigits = set("0123456789abcdef")
    try:
        pub = base64.b64decode(req["pubkey"], validate=True)
    except ValueError:
        raise ValueError("bad key material") from None
    hex64 = all(len(req[k]) == 64 and set(req[k]) <= hexdigits for k in ("fingerprint", "peer_fingerprint", "proof"))
    if len(pub) != 32 or not hex64 or not NONCE_MIN <= len(req["nonce"]) <= NONCE_MAX or not req["nonce"].isascii():
        raise ValueError("bad key material")
    return name, url


def accept_pairing(req: dict) -> dict:
    """The machine showing the code. A malformed request is refused without touching the code; a well-formed one
    that fails refuses and burns the code; MAX_FAILS of those lock pairing."""
    name, url = _pairing_shape(req)          # before any state: junk must not burn a code someone is about to type
    with _mu:
        now = time.time()
        if now < _locked_until[0]:
            raise AuthError("pairing is locked after repeated wrong codes; try again later")
        me = ensure_identity()
        try:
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
    with _mu, engine.lock:
        a = engine.db().execute("DELETE FROM peer_links WHERE name=?", (name,)).rowcount
        engine.db().execute("DELETE FROM peers WHERE name=?", (name,))
    return bool(a)


def peers() -> list[dict]:
    with engine.lock:
        rows = engine.db().execute("SELECT name, url, pubkey, fingerprint, added_at, pq_pubkey, pq_fingerprint FROM peer_links "
                                   "ORDER BY name").fetchall()
    return [{"name": r[0], "url": r[1], "pubkey": r[2], "fingerprint": r[3], "added_at": r[4], "pq_pubkey": r[5],
             "pq_fingerprint": r[6]} for r in rows]


# ---- signed requests ---------------------------------------------------------------
def _message(method: str, path: str, ts: str, nonce: str, body: bytes) -> bytes:
    return "\n".join([method.upper(), path, ts, nonce, hashlib.sha256(body).hexdigest()]).encode()


def sign_headers(method: str, path: str, body: bytes) -> dict:
    me = ensure_identity()
    ts = str(int(time.time()))
    # Ed25519 is deterministic: without a nonce two identical requests in one second would look like a replay
    nonce = secrets.token_hex(12)
    msg = _message(method, path, ts, nonce, body)
    # both, always: a peer on older code reads only the Ed25519 one, an upgraded peer requires both
    return {"X-Lessons-Node": engine.NODE, "X-Lessons-Time": ts, "X-Lessons-Nonce": nonce,
            "X-Lessons-Signature": base64.b64encode(me["_priv"].sign(msg)).decode(),
            "X-Lessons-PQ-Signature": base64.b64encode(me["_pq_priv"].sign(REQ_PREFIX + msg)).decode()}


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
        msg = _message(method, path, ts, nonce, body)
        raw_sig = base64.b64decode(sig, validate=True)
        Ed25519PublicKey.from_public_bytes(base64.b64decode(peer["pubkey"])).verify(raw_sig, msg)
        if peer.get("pq_pubkey"):                     # once a peer has announced its ML-DSA key, never accept less
            _pq_verify(peer["pq_pubkey"], headers.get("x-lessons-pq-signature") or "", REQ_PREFIX + msg)
    except (ValueError, InvalidSignature):
        raise AuthError("bad signature") from None
    with _mu:
        now = time.time()
        for k in [k for k, t in _seen_sigs.items() if now - t > 2 * MAX_SKEW_S]:
            del _seen_sigs[k]
        # keyed on the decoded bytes: the same signature in another base64 spelling is the same request
        if raw_sig in _seen_sigs:
            raise AuthError("replayed request")
        while len(_seen_sigs) >= MAX_SEEN_SIGS:
            del _seen_sigs[next(iter(_seen_sigs))]                # oldest first (insertion order)
        _seen_sigs[raw_sig] = now
    return node


class _Conn(http.client.HTTPSConnection):
    """HTTPSConnection that sends a chosen TLS server name (PQ_SNI) instead of the host's."""
    sni: str | None = None

    def connect(self):
        http.client.HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.sni or self.host)


def https(url: str, fingerprint: str | None, method: str, path: str, body: dict | None = None, sign: bool = True,
          timeout: float = 30, sni: str | None = None) -> tuple[dict, str]:
    """HTTPS to a peer. With a fingerprint, nothing is sent unless the certificate matches it. Returns (json, seen fp)."""
    u = urlparse(url)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # trust comes from the pinned fingerprint, not from a CA
    if sni:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    conn = _Conn(u.hostname, u.port, timeout=timeout, context=ctx)
    conn.sni = sni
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
    """A signed request to a paired peer: over its ML-DSA certificate once it announced one (no fallback to the
    classic certificate after that, so nobody can downgrade the connection), else the classic path."""
    if peer.get("pq_fingerprint"):
        return https(peer["url"], peer["pq_fingerprint"], method, path, body, sign=True, timeout=timeout, sni=PQ_SNI)[0]
    return https(peer["url"], peer["fingerprint"], method, path, body, sign=True, timeout=timeout)[0]


# ---- post-quantum upgrade of a pairing ----------------------------------------------------
def _pq_verify(pub_b64: str, sig_b64: str, msg: bytes) -> None:
    """ValueError or InvalidSignature unless sig is the ML-DSA-65 signature of msg by pub."""
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
    sig = base64.b64decode(sig_b64 or "", validate=True)
    if len(sig) != PQ_SIG_LEN:
        raise ValueError("missing or malformed ML-DSA signature")
    MLDSA65PublicKey.from_public_bytes(base64.b64decode(pub_b64, validate=True)).verify(sig, msg)


def _announce_msg(node: str, pq_pubkey: str, pq_fingerprint: str) -> bytes:
    return ANNOUNCE_PREFIX + "\n".join([node, pq_pubkey, pq_fingerprint]).encode()


def announcement() -> dict:
    """This server's ML-DSA key and certificate fingerprint, with proof it holds the key."""
    me = ensure_identity()
    proof = me["_pq_priv"].sign(_announce_msg(engine.NODE, me["pq_pubkey"], me["pq_fingerprint"]))
    return {"node": engine.NODE, "pq_pubkey": me["pq_pubkey"], "pq_fingerprint": me["pq_fingerprint"],
            "proof": base64.b64encode(proof).decode()}


def store_announcement(name: str, a: dict) -> bool:
    """Record a peer's ML-DSA key and certificate fingerprint, received over its authenticated channel. True if new.
    The same values again are fine; different ones are refused: a key is changed only by pairing again."""
    from cryptography.exceptions import InvalidSignature
    try:
        pub, fp, proof = a.get("pq_pubkey"), a.get("pq_fingerprint"), a.get("proof")
        if not (isinstance(pub, str) and isinstance(fp, str) and isinstance(proof, str)):
            raise ValueError("missing fields")
        if len(base64.b64decode(pub, validate=True)) != PQ_PUB_LEN or len(fp) != 64 or not all(c in "0123456789abcdef" for c in fp):
            raise ValueError("bad key material")
        _pq_verify(pub, proof, _announce_msg(name, pub, fp))
    except (ValueError, InvalidSignature, TypeError):
        raise AuthError("bad post-quantum announcement") from None
    with _mu:
        peer = next((p for p in peers() if p["name"] == name), None)
        if not peer:
            raise AuthError("not a paired peer")
        if peer.get("pq_pubkey"):
            if (peer["pq_pubkey"], peer["pq_fingerprint"]) != (pub, fp):
                raise AuthError("this peer already has a different post-quantum key; remove it and pair again to change it")
            return False
        with engine.lock:
            engine.db().execute("UPDATE peer_links SET pq_pubkey=?, pq_fingerprint=? WHERE name=?", (pub, fp, name))
    return True


def upgrade(peer: dict) -> bool:
    """Swap ML-DSA keys with a paired peer over the classic signed channel. False if the peer runs older code
    (it has no /sync/pq yet); it is asked again later."""
    try:
        reply = https(peer["url"], peer["fingerprint"], "POST", "/sync/pq", announcement(), sign=True)[0]
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return False
        if "HTTP 409" in str(e):
            raise AuthError(f"the peer refused our post-quantum key: {str(e)[-160:]}") from None
        raise
    store_announcement(peer["name"], reply)
    return True
