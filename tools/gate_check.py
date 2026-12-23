#!/usr/bin/env python3
"""Windows: start the gate again when nothing listens on its port.

The gate's supervisor (gate/gate.py, supervise()) restarts a gate that exits, but nothing restarted the supervisor: on
2026-12-16 both vanished from the PC without a line in any log, and 8765 stayed dark for five days, until someone looked.
On macOS launchd's KeepAlive covers this. Here the scheduled task LessonsGateCheck (tools/install_gate.py) runs this
every 5 minutes with pythonw, so no window appears. While the port is taken it does nothing. When it is refused three
times in a row it runs the LessonsGate task and writes a line to logs/gate-native.log, which also tells when a gate went
away. A supervisor that is still there keeps its lock, and the second one leaves (gate.py, supervisor_lock()).
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

LOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "gate-native.log")


def refused(port: int, tries: int = 3, gap: float = 5.0) -> bool:
    """True only when every try is refused. A slow answer is a busy gate, not a missing one."""
    for i in range(tries):
        if i:
            time.sleep(gap)
        try:
            socket.create_connection(("127.0.0.1", port), timeout=10).close()
            return False
        except ConnectionRefusedError:
            pass
        except OSError:
            return False
    return True


def start(task: str) -> str:
    r = subprocess.run(["schtasks", "/Run", "/TN", task], capture_output=True, text=True, errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return "started" if r.returncode == 0 else f"could not start it: {(r.stderr or r.stdout).strip()}"


def main(port: int = 8765, task: str = "LessonsGate", log: str = LOG, gap: float = 5.0) -> int:
    if not refused(port, gap=gap):
        return 0
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} check: nothing listens on 127.0.0.1:{port}; task {task} {start(task)}"
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(*(int(a) if a.isdigit() else a for a in sys.argv[1:])))
