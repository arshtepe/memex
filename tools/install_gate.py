#!/usr/bin/env python3
"""Install the memory server's front door the same way on every machine.

gate/gate.py runs natively, started by the OS at login, and owns 127.0.0.1:8765 with the MCP handshake copy on. The
memory container's own gate moves to 127.0.0.1:8764 behind it (GATE_HOST_PORT in .env). Running outside Docker is the
point: a Docker restart or a reboot never leaves 8765 dark, a session that connects meanwhile gets its tools from the
copy, and its memory calls wait in the gate until the server is back (see the docstring in gate/gate.py).

The only per-machine part is the starter: a launchd agent on macOS, a logon scheduled task on Windows (plus one that
checks every 5 minutes that the gate is there; to keep the gate stopped, disable LessonsGateCheck first). Docker Desktop
must also start at login, since the containers only come back (restart: unless-stopped) once Docker runs; this
checks that setting and turns it on if it is off.

It also gives this machine its local token: ~/.memex/token, readable only by this user (chmod 600; on Windows an ACL
with only this user). The hooks, the gate's own calls and Claude Code's MCP connection (headersHelper, set on the
`lessons` entry of every .claude.json it finds) send it; the server's loopback port asks for it (auth.py).

    python3 tools/install_gate.py          # install or refresh; safe to run again
    python3 tools/install_gate.py --keys   # only the Qdrant key and the local token: run before the first `compose up`
    python3 tools/install_gate.py --check  # report only
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMEX = os.path.join(os.path.expanduser("~"), ".memex")
TOKEN = os.path.join(MEMEX, "token")
LABEL = "com.lessons-mem0.gate"
ENV = {
    "GATE_LISTEN": "8765",
    "GATE_LISTEN_HOST": "127.0.0.1",          # the no-token trusted port: loopback only, never 0.0.0.0
    "GATE_BACKEND_HOST": "127.0.0.1",
    "GATE_BACKEND_PORT": "8764",
    "GATE_HOLD_SECONDS": "900",
    "GATE_LOG": os.path.join(ROOT, "logs", "gate-native.log"),
    "GATE_MCP_CACHE": os.path.join(ROOT, "logs", "gate-mcp-cache.json"),
    "GATE_RECOVER_DIR": ROOT,                  # recovery: restart Docker / recreate the containers (gate/gate.py)
    "GATE_TOKEN_FILE": TOKEN,                  # the gate's own calls (handshake copy, health probe) carry the token
}


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, **kw)


PINNED_ENV = {
    "GATE_HOST_PORT": "8764",                  # the container gate stops holding 8765
    # Containers and the memory volume are named after the compose project, which defaults to the folder name. The
    # repo moved from ~/.claude/lessons-mem0 to ~/.memex/memex on 2026-10-01; the name stays, so nothing is recreated
    # empty.
    "COMPOSE_PROJECT_NAME": "lessons-mem0",
}


def ensure_host_port() -> list[str]:
    """The PINNED_ENV lines in .env. Never prints the file."""
    path = os.path.join(ROOT, ".env")
    try:
        lines = open(path).read().splitlines()
    except OSError:
        lines = []
    added = [k for k, v in PINNED_ENV.items() if f"{k}={v}" not in (l.strip() for l in lines)]
    if not added:
        return []
    lines = [l for l in lines if l.split("=", 1)[0].strip() not in added] + [f"{k}={PINNED_ENV[k]}" for k in added]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return [f".env: {k}={PINNED_ENV[k]} set" for k in added]


def ensure_hook_paths() -> list[str]:
    """Point the memex hooks in every Claude config's settings.json at this checkout. Before 2026-10-01 the repo lived at
    ~/.claude/lessons-mem0. Backs each file up first and changes nothing else in it."""
    home = os.path.expanduser("~")
    new = "/" + os.path.relpath(ROOT, home).replace(os.sep, "/") + "/hooks/"
    out = []
    dirs = [os.path.join(home, ".claude")] + [os.path.join(home, d) for d in sorted(os.listdir(home)) if d.startswith(".claude-")]
    seen = set()
    for d in dirs:
        path = os.path.join(d, "settings.json")
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(path):
            continue
        seen.add(real)
        text = open(path, encoding="utf-8").read()
        win = new.replace("/", "\\\\")                      # the same path as a JSON string with backslashes
        fixed = text.replace("/.claude/lessons-mem0/hooks/", new).replace("\\\\.claude\\\\lessons-mem0\\\\hooks\\\\", win)
        if fixed == text:
            continue
        backup = f"{path}.bak-memex-{time.strftime('%Y%m%d%H%M%S')}"
        with open(backup, "w", encoding="utf-8") as fh:
            fh.write(text)
        with open(path + ".tmp-memex", "w", encoding="utf-8") as fh:
            fh.write(fixed)
        os.chmod(path + ".tmp-memex", os.stat(path).st_mode & 0o777)
        os.replace(path + ".tmp-memex", path)
        out.append(f"hooks in {path} now run from {ROOT} (backup {os.path.basename(backup)})")
    return out


def ensure_qdrant_key() -> bool:
    """QDRANT_API_KEY in .env (see tools/qdrant_key.py). Generated once, never printed."""
    import secrets
    path = os.path.join(ROOT, ".env")
    try:
        lines = open(path).read().splitlines()
    except OSError:
        lines = []
    if any(l.startswith("QDRANT_API_KEY=") and l.split("=", 1)[1].strip() for l in lines):
        return False
    lines = [l for l in lines if not l.startswith("QDRANT_API_KEY=")] + [f"QDRANT_API_KEY={secrets.token_urlsafe(32)}"]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return True


OVERRIDE = os.path.join(ROOT, "docker-compose.override.yml")
OVERRIDE_BODY = """# Written by tools/install_gate.py because .env has LESSONS_SYNC=on: publishes the sync port (HTTPS, signed requests,
# paired by code) on LESSONS_LAN_BIND, the Tailscale address. Removed again when sync is off.
services:
  lessons:
    ports:
      - "${LESSONS_LAN_BIND:-127.0.0.1}:8767:8767"
"""


def env_value(key: str) -> str:
    try:
        for line in open(os.path.join(ROOT, ".env")):
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def ensure_sync_port() -> list[str]:
    """docker-compose.override.yml publishes 8767 only when LESSONS_SYNC=on; a single-computer install publishes nothing
    beyond loopback. Returns what changed (the lessons container must be recreated for it)."""
    on = env_value("LESSONS_SYNC").lower() in ("on", "1", "true", "yes")
    current = open(OVERRIDE).read() if os.path.exists(OVERRIDE) else None
    if on and current != OVERRIDE_BODY:
        with open(OVERRIDE, "w") as fh:
            fh.write(OVERRIDE_BODY)
        return [f"sync on: port 8767 published on {env_value('LESSONS_LAN_BIND') or '127.0.0.1'} (docker-compose.override.yml)"]
    if not on and current is not None and current.startswith("# Written by tools/install_gate.py"):
        os.remove(OVERRIDE)
        return ["sync off: docker-compose.override.yml removed, no sync port"]
    return []


def ensure_token() -> list[str]:
    """~/.memex/token for this machine, readable only by this user. Prints nothing secret."""
    if platform.system() != "Windows" and os.path.exists(os.path.join(ROOT, ".env")):
        os.chmod(os.path.join(ROOT, ".env"), 0o600)          # it holds the Qdrant key; an old .env may be 644
    os.makedirs(MEMEX, exist_ok=True)
    out = []
    if not (os.path.exists(TOKEN) and open(TOKEN).read().strip()):
        name = "local-" + "".join(c if c.isalnum() or c in "-_." else "-" for c in platform.node().split(".")[0].lower())
        sh([sys.executable, "tools/tokens.py", "revoke", "--name", name])     # a lost file: retire its old hash
        r = sh([sys.executable, "tools/tokens.py", "create", "--name", name, "--write-to", TOKEN])
        out.append(r.stdout.strip() or r.stderr.strip())
    if platform.system() == "Windows":
        user = os.environ.get("USERNAME", "")
        # The folder: this user and SYSTEM, inherited by everything in it (the repo and workspaces live here, and
        # Docker Desktop and the gate run unelevated, so a folder left to Administrators only cannot be read). The
        # token: this user alone.
        sh(["icacls", MEMEX, "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "SYSTEM:(OI)(CI)F"])
        sh(["icacls", TOKEN, "/inheritance:r", "/grant:r", f"{user}:F"])
    else:
        os.chmod(MEMEX, 0o700)
        os.chmod(TOKEN, 0o600)
    out.append(f"local token: {TOKEN} (only this user can read it)")
    return out


def ensure_headers_helper() -> list[str]:
    """Point the `lessons` MCP entry of every Claude config at tools/mcp_headers.py, so its connection carries the
    token. Backs each file up first; changes nothing else in it and never prints it."""
    python = "/usr/bin/python3" if platform.system() == "Darwin" else sys.executable
    helper = f'"{python}" "{os.path.join(ROOT, "tools", "mcp_headers.py")}"'
    home = os.path.expanduser("~")
    files = [os.path.join(home, ".claude.json")]
    files += [os.path.join(home, d, ".claude.json") for d in sorted(os.listdir(home)) if d.startswith(".claude-")]
    out = []
    for path in files:
        try:
            doc = json.load(open(path))
        except (OSError, ValueError):
            continue
        entry = (doc.get("mcpServers") or {}).get("lessons")
        if not isinstance(entry, dict) or entry.get("type") != "http" or entry.get("headersHelper") == helper:
            continue
        backup = f"{path}.bak-memex-{time.strftime('%Y%m%d%H%M%S')}"
        with open(backup, "w") as fh:
            fh.write(open(path).read())
        os.chmod(backup, 0o600)
        entry["headersHelper"] = helper
        tmp = path + ".tmp-memex"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh, indent=2)
        if platform.system() != "Windows":
            os.chmod(tmp, os.stat(path).st_mode & 0o777 & ~0o077)     # keep it private, as Claude Code writes it
        os.replace(tmp, path)
        out.append(f"headersHelper set on the lessons MCP entry in {path} (backup {os.path.basename(backup)}); "
                   "sessions started from now on send the token")
    return out


def plist(python: str) -> str:
    env = "".join(f"\n      <key>{k}</key><string>{v}</string>" for k, v in ENV.items())
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
  <dict>
    <key>Label</key><string>{LABEL}</string>
    <key>ProgramArguments</key>
    <array><string>{python}</string><string>{os.path.join(ROOT, "gate", "gate.py")}</string></array>
    <key>EnvironmentVariables</key>
    <dict>{env}
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardErrorPath</key><string>{os.path.join(ROOT, "logs", "gate-native.stderr")}</string>
  </dict>
</plist>
"""


def docker_autostart(check: bool) -> str:
    if platform.system() == "Darwin":
        paths = [os.path.expanduser("~/Library/Group Containers/group.com.docker/settings.json")]
        keys = ("autoStart",)
    else:
        appdata = os.environ.get("APPDATA", "")
        paths = [os.path.join(appdata, "Docker", "settings-store.json"), os.path.join(appdata, "Docker", "settings.json")]
        keys = ("AutoStart", "autoStart")
    for path in paths:
        try:
            doc = json.load(open(path))
        except (OSError, ValueError):
            continue
        key = next((k for k in keys if k in doc), keys[0])
        if doc.get(key) is True:
            return f"Docker Desktop starts at login ({os.path.basename(path)} {key}=true)"
        if check:
            return f"Docker Desktop does NOT start at login ({os.path.basename(path)} {key}={doc.get(key)!r})"
        doc[key] = True
        with open(path, "w") as fh:
            json.dump(doc, fh, indent=2)
        return f"Docker Desktop set to start at login ({os.path.basename(path)} {key}=true); it takes effect at the next login"
    return "Docker Desktop settings file not found: turn on 'Start Docker Desktop when you sign in' by hand"


def listening(port: int) -> bool:
    import socket
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


STAMP = os.path.join(ROOT, "logs", "gate-native.stamp")


def gate_stamp(extra: str) -> str:
    """What the running native gate was started from: gate.py, the starter and its settings."""
    import hashlib
    h = hashlib.sha256(open(os.path.join(ROOT, "gate", "gate.py"), "rb").read())
    h.update(json.dumps(ENV, sort_keys=True).encode() + extra.encode())
    return h.hexdigest()


def gate_current(stamp: str) -> bool:
    """True when the gate on 8765 already runs this code: then it is left alone. Restarting it leaves 8765 refusing for
    a moment, and a session that calls in that moment loses its memory tools for good (Claude Code never reconnects)."""
    try:
        return listening(8765) and open(STAMP).read().strip() == stamp
    except OSError:
        return False


def save_stamp(stamp: str) -> None:
    os.makedirs(os.path.dirname(STAMP), exist_ok=True)
    with open(STAMP, "w") as fh:
        fh.write(stamp + "\n")


def install_mac() -> list[str]:
    out = []
    agent = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
    body = plist("/usr/bin/python3")          # stdlib only; the system Python is always there and never upgraded away
    changed = not os.path.exists(agent) or open(agent).read() != body
    stamp = gate_stamp(body)
    if not changed and gate_current(stamp):
        sh(["docker", "compose", "up", "-d", "gate"])    # a no-op while the container gate runs
        return [f"launch agent unchanged and the gate on 8765 runs this code: left running ({agent})"]
    if changed:
        with open(agent, "w") as fh:
            fh.write(body)
    uid = str(os.getuid())
    # the container gate first (it moves to 8764 and frees 8765), so the native gate is down only for its own restart
    sh(["docker", "compose", "up", "-d", "gate"])
    sh(["launchctl", "bootout", f"gui/{uid}/{LABEL}"])
    for _ in range(20):
        if not listening(8765):
            break
        time.sleep(0.1)
    r = sh(["launchctl", "bootstrap", f"gui/{uid}", agent])
    save_stamp(stamp)
    out.append(f"launch agent {'written' if changed else 'unchanged'} and loaded: {agent}"
               + (f" ({r.stderr.strip()})" if r.returncode else ""))
    return out


def install_windows() -> list[str]:
    cmd = os.path.join(ROOT, "tools", "gate-native.cmd")
    sh(["schtasks", "/Create", "/TN", "LessonsGate", "/SC", "ONLOGON", "/TR", cmd, "/F"])
    # schtasks cannot set a priority and gives tasks 7, below normal: with every core busy the gate then got no processor
    # time at all (2026-12-23). 5 is normal.
    # Nor can it clear the default that keeps a task from starting on battery. LessonsGateCheck starts the gate again when
    # its supervisor is gone (tools/gate_check.py); pythonw, so nothing flashes on the desktop every 5 minutes.
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    sh(["schtasks", "/Create", "/TN", "LessonsGateCheck", "/SC", "MINUTE", "/MO", "5", "/F",
        "/TR", f'"{pythonw if os.path.exists(pythonw) else "pythonw"}" "{os.path.join(ROOT, "tools", "gate_check.py")}"'])
    sh(["powershell", "-NoProfile", "-Command",
        "foreach ($n in 'LessonsGate', 'LessonsGateCheck') { $t = Get-ScheduledTask -TaskName $n; $t.Settings.Priority = 5; "
        "$t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; "
        "$t | Set-ScheduledTask | Out-Null }"])
    stamp = gate_stamp(open(cmd).read())
    if gate_current(stamp):
        sh(["docker", "compose", "up", "-d", "gate"])
        return ["scheduled task LessonsGate registered; the gate on 8765 runs this code: left running"]
    sh(["docker", "compose", "up", "-d", "gate"])         # before the native gate stops, not while it is down
    # every gate process (the supervisor and its child), so the supervisor does not start the old code again; not this
    # PowerShell, whose own command line matches too
    sh(["powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*gate\\gate.py*' -and $_.ProcessId -ne $PID } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"])
    for line in sh(["cmd", "/c", "netstat -ano | findstr LISTENING | findstr 127.0.0.1:8765"]).stdout.splitlines():
        sh(["taskkill", "/PID", line.split()[-1], "/F"])
    sh(["schtasks", "/Run", "/TN", "LessonsGate"])
    save_stamp(stamp)
    return ["scheduled task LessonsGate registered and started (the gate restarts itself if it exits)"]


def main() -> int:
    check = "--check" in sys.argv
    report = []
    if "--keys" in sys.argv:
        report += ensure_host_port()
        report.append(".env: QDRANT_API_KEY added" if ensure_qdrant_key() else ".env: QDRANT_API_KEY present")
        print("\n".join(report + ensure_token()))
        return 0
    if not check:
        report += ensure_host_port()
        report += ensure_hook_paths()
        if ensure_qdrant_key():
            sh(["docker", "compose", "up", "-d", "qdrant", "lessons"])     # both pick up the new key together
            report.append(".env: QDRANT_API_KEY added; qdrant and lessons recreated with it")
        report += ensure_token()
        report += ensure_headers_helper()
        sync = ensure_sync_port()
        if sync:
            sh(["docker", "compose", "up", "-d", "lessons"])
            report += sync
        report += install_mac() if platform.system() == "Darwin" else install_windows()
        for _ in range(30):
            if listening(8765):
                break
            time.sleep(0.5)
    report.append(docker_autostart(check))
    report.append(f"127.0.0.1:8765 {'answers' if listening(8765) else 'DOES NOT answer'}; "
                  f"container gate on 8764 {'answers' if listening(8764) else 'does not answer'}")
    print("\n".join(report))
    return 0 if listening(8765) else 1


if __name__ == "__main__":
    raise SystemExit(main())
