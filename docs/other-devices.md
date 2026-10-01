# Using the memory server from another device

The server runs on one Mac (the host). Sessions on the host use the loopback port 8765 with no token. Other
devices use the LAN port 8766, where every request needs that device's own token (auth.py). One store: what a
session records on any device is there for every other device on the next prompt. For a machine that should keep
working when the host is off, run a second server that syncs instead: docs/two-servers.md.

## On the host, once

1. Publish the device port, which docker-compose.yml leaves closed: a `docker-compose.override.yml` next to it with
   `services: {lessons: {ports: ["<host Tailscale IP>:8766:8766"]}}`, then `docker compose up -d lessons`. 8766 is
   plain HTTP, so bind it to a VPN address, not 0.0.0.0. Allow Docker through the macOS firewall if asked.
2. For each device: `python3 tools/tokens.py create --name <device>`. It prints the token once. Copy it to the
   device by hand (AirDrop, a password manager). Never paste it into a chat. `tools/tokens.py revoke --name <device>`
   cuts a device off immediately.

## On the device

1. `git clone <this repo> ~/.claude/lessons-mem0` (hooks and tools; the device runs no server).
2. Save the token: `~/.claude/lessons-mem0/.server_token`, then `chmod 600` it.
3. `export LESSONS_SERVER=http://<host LAN IP>:8766` in the shell profile Claude Code starts from.
4. Hooks: copy the `hooks` section of the host's `~/.claude/settings.json` (paths under `$HOME/.claude/lessons-mem0`).
5. MCP: in `~/.claude.json`, the `lessons` server entry:
   `{"type": "http", "url": "http://<host LAN IP>:8766/mcp", "headersHelper": "python3 $HOME/.claude/lessons-mem0/tools/mcp_headers.py"}`

Check: a new session's start shows "# Memories from past sessions" and the board lists it as "on <device>".

## What is and is not protected

Tokens are 256-bit random: guessing is not feasible, and 10 failures from an address block it for 15 minutes.
Traffic on the LAN port is plain HTTP, so anyone who can read your network traffic (a shared or untrusted Wi-Fi)
could read a token in transit. On a network you do not control, use a VPN such as Tailscale and point
LESSONS_SERVER at the host's VPN address instead.
