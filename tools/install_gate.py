#!/usr/bin/env python3
"""Install the memory server's front door the same way on every machine.

gate/gate.py runs natively, started by the OS at login, and owns 127.0.0.1:8765 with the MCP handshake copy on. The
memory container's own gate moves to 127.0.0.1:8764 behind it (GATE_HOST_PORT in .env). Running outside Docker is the
point: a Docker restart or a reboot never leaves 8765 dark, a session that connects meanwhile gets its tools from the
copy, and its memory calls wait in the gate until the server is back (see the docstring in gate/gate.py).

The only per-machine part is the starter: a launchd agent on macOS, a logon scheduled task on Windows. Docker Desktop
must also start at login, since the containers only come back (restart: unless-stopped) once Docker runs; this
checks that setting and turns it on if it is off.

    python3 tools/install_gate.py          # install or refresh; safe to run again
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
}


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, **kw)


def ensure_host_port() -> bool:
    """GATE_HOST_PORT=8764 in .env, so the container gate stops holding 8765. Never prints the file."""
    path = os.path.join(ROOT, ".env")
    try:
        lines = open(path).read().splitlines()
    except OSError:
        lines = []
    if any(l.strip() == "GATE_HOST_PORT=8764" for l in lines):
        return False
    lines = [l for l in lines if not l.strip().startswith("GATE_HOST_PORT=")] + ["GATE_HOST_PORT=8764"]
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return True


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


def install_mac() -> list[str]:
    out = []
    agent = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
    body = plist("/usr/bin/python3")          # stdlib only; the system Python is always there and never upgraded away
    changed = not os.path.exists(agent) or open(agent).read() != body
    if changed:
        with open(agent, "w") as fh:
            fh.write(body)
    uid = str(os.getuid())
    sh(["launchctl", "bootout", f"gui/{uid}/{LABEL}"])
    sh(["docker", "compose", "up", "-d", "gate"])        # the container gate moves to 8764 and frees 8765
    for _ in range(20):
        if not listening(8765):
            break
        time.sleep(0.5)
    r = sh(["launchctl", "bootstrap", f"gui/{uid}", agent])
    out.append(f"launch agent {'written' if changed else 'unchanged'} and loaded: {agent}"
               + (f" ({r.stderr.strip()})" if r.returncode else ""))
    return out


def install_windows() -> list[str]:
    cmd = os.path.join(ROOT, "tools", "gate-native.cmd")
    sh(["schtasks", "/Create", "/TN", "LessonsGate", "/SC", "ONLOGON", "/TR", cmd, "/F"])
    for line in sh(["cmd", "/c", "netstat -ano | findstr LISTENING | findstr 127.0.0.1:8765"]).stdout.splitlines():
        sh(["taskkill", "/PID", line.split()[-1], "/F"])      # restart on the current code
    sh(["docker", "compose", "up", "-d", "gate"])
    sh(["schtasks", "/Run", "/TN", "LessonsGate"])
    return ["scheduled task LessonsGate registered and started"]


def main() -> int:
    check = "--check" in sys.argv
    report = []
    if not check:
        if ensure_host_port():
            report.append(".env: GATE_HOST_PORT=8764 added")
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
