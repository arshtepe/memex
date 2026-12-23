# Two servers that sync (e.g. the Mac and a PC)

Each machine runs its own full server (docs/SETUP.md sections 2 to 6 as a host). Sessions on each machine talk to their
own server on loopback, so memory keeps working when the other machine is off or the network is down. The servers
replicate every memory write to each other in the background over port 8767 (`sync/`, with the memory-specific rules in `memory_sync.py`).

This is different from docs/other-devices.md, where a device runs no server and every call goes to one host.

## How it behaves

- Every write lands in the local store first, then is sent to the peer within seconds (every 10s, or at once on
  `pair.py now`). A machine that was off catches up when it comes back; nothing is lost while one side is away.
- Both sides can edit the same memory. Edited fields: the later write wins per field. Feedback counters and
  confidence: both sides' feedback adds up. Evidence notes: both are kept. Delete: wins over older edits.
- If both machines supersede the same memory before syncing, both successors are kept and the old memory gets
  `needs_review` listing them; resolve it by superseding one into the other (`lessons_review` lists them).
- The owner id (`LESSONS_USER`) and coordination state (sessions, locks, resources) are per machine and never sync.

## Security

- Pairing uses a 7-character code shown on one machine and typed on the other: letters and digits, with at most
  3 special characters. It lives 60 seconds and works once; a wrong code burns it, and 5 wrong codes lock pairing for 10
  minutes. The code never crosses the network: each side proves it knows it (Argon2id, 64 MiB, + HMAC over both keys and both
  certificates), so someone in between can neither learn it nor insert their own key.
- Pairing swaps public keys. Nothing secret is copied between the machines and no token is stored in a file you edit.
- Afterwards every request is signed with the machine's Ed25519 key (timestamp, nonce, body hash; replays refused)
  and sent over TLS pinned to the certificate seen at pairing. Port 8767 serves only the sync routes; pairing
  codes, status and peer management are available only on the machine itself (port 8765).
- Post-quantum: the TLS key exchange is hybrid ML-KEM (X25519MLKEM768, OpenSSL 3.5's default), so recorded traffic
  cannot be decrypted later by a quantum computer. Each server also has ML-DSA-65 keys. Two paired servers that both
  run this code swap them once on their own (`POST /sync/pq`, signed); from then on every request needs a valid
  ML-DSA signature as well as the Ed25519 one, and the connection uses the server's ML-DSA certificate (pinned, no
  fallback to the classic one). A peer on older code keeps the classic path until it is updated. `/sync/status` shows
  `post_quantum` per peer. A stored ML-DSA key is never replaced: to change it, remove the peer and pair again.
- Keys live in the server's data volume (`/data/tls`). `pair.py remove <peer>` revokes a peer at once.

## Setup (instructions for an LLM agent)

Ask the user: the name for each machine (e.g. `mac`, `pc`), each machine's LAN address, and whether the network is
trusted. On an untrusted network use a VPN such as Tailscale and its addresses; the protocol is safe on an open
network, but a VPN keeps the ports off it.

On EACH machine, after it runs as a host (docs/SETUP.md sections 2 to 6, including `tools/install_gate.py`: each
machine runs its own native gate on 8765, which also repairs that machine's Docker when it breaks):

1. In `.env` next to docker-compose.yml, turn sync on, set a unique name and the address the sync port listens on
   (this machine's Tailscale address; 0.0.0.0 only on a trusted network):

       LESSONS_SYNC=on
       LESSONS_DEVICE_NAME=<this machine's name>
       LESSONS_LAN_BIND=<this machine's Tailscale IP>

   Pick the name once: it is written into every operation this machine creates. Then `python3 tools/install_gate.py`:
   it publishes the sync port (docker-compose.override.yml) and recreates the server. Sync is off on a fresh install,
   with no sync port at all.
   Check: `python3 tools/pair.py status` prints `this server: '<name>'`.
2. Allow inbound TCP 8767 from the LAN. macOS: allow Docker when the firewall asks. Windows (Docker Desktop, WSL2),
   in an admin PowerShell: `New-NetFirewallRule -DisplayName "lessons sync" -Direction Inbound -Protocol TCP
   -LocalPort 8767 -Action Allow -Profile Private`.
   Check from the OTHER machine: `curl -sk -o /dev/null -w '%{http_code}' https://<this machine>:8767/sync/ops`
   prints `401` (reachable, and refuses an unsigned request).

Pair, once. Start the second machine with an EMPTY store; it receives everything from the first. If both already hold
memories they are merged, which is fine but can leave near-duplicates for the daily review.

3. On the machine that has the memories: `python3 tools/pair.py code`. Ask the user to read you the code (or run the
   next step yourself if you have a session on both machines). The code expires in 60 seconds; get a fresh one if needed.
4. On the other machine: `python3 tools/pair.py connect https://<first machine's address>:8767 --code '<code>'`
   (quote it: it contains a special character; on Windows run this from PowerShell, because cmd expands a `%` in the
   code). If the first machine cannot reach this one at the address it
   guesses, add `--my-url https://<this machine's address>:8767`.

Check on both machines: `python3 tools/pair.py status` lists the other one with a recent `last good sync`, and
`curl -s localhost:8765/health` shows the same `points` on both after a few seconds.

## Operating

- `pair.py status`: peers, last good sync, counts, last error. An error while the other machine is off is normal.
- `pair.py now`: sync immediately. `pair.py remove <peer>`: stop syncing and forget its key (run it on both).
- If an address changes, pair again with the new address (it replaces the old link).
- "pairing is locked": 5 wrong codes; wait 10 minutes or restart the server on that machine.
- Deploy code changes to both machines. Both must run the same sync protocol version. macOS: `tools/deploy.sh`
  (tests, then rebuild). Windows: `git pull`, then `docker build -t lessons-mem0-lessons:latest .` and
  `docker compose up -d --force-recreate lessons`, and confirm the new code by reading a constant out of the running
  container (`docker exec -i lessons-mem0-lessons-1 python3 -c "import server; print(server.NEAR_SCORE)"`): compose
  reports "Running" and `/health` answers ok even when it kept the old image. After changing `gate/gate.py`, restart
  the native gate (macOS `launchctl kickstart -k gui/$(id -u)/com.lessons-mem0.gate`; Windows: end the process
  listening on 127.0.0.1:8765; its supervisor starts the new code within seconds, and if the supervisor is gone too, the
  `LessonsGateCheck` task starts it within 5 minutes).
- One machine can pick memories for both: if only one has the selector model, set `LESSONS_SELECTOR_VIA=<that peer's
  name>` in the other's `.env`, and it asks its peer to select.
