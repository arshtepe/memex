#!/usr/bin/env python3
"""Turn the daily memory backup (tools/backup.py) on or off with the system scheduler: no Claude session involved.

    python3 tools/install_backup.py --enable [--dir PATH] [--time HH:MM] [--keep DAYS]
    python3 tools/install_backup.py --disable          # stops the schedule; existing backups are kept
    python3 tools/install_backup.py --check

macOS: a launchd agent (com.lessons-mem0.backup) run by /usr/bin/python3. Windows: a Task Scheduler task
(LessonsBackup, daily). Linux: a line in the user's crontab. The choices go to .env (LESSONS_BACKUP=on,
LESSONS_BACKUP_DIR, LESSONS_BACKUP_KEEP, LESSONS_BACKUP_TIME), so a re-run keeps them. --enable also takes one
backup straight away and fails if it does not work, so a broken setup is found now and not on the day it is needed.
"""
from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import backup  # noqa: E402

LABEL = "com.lessons-mem0.backup"
TASK = "LessonsBackup"
SCRIPT = os.path.join(ROOT, "tools", "backup.py")


def set_env(values: dict) -> None:
    """Set these keys in .env, keeping every other line. Never prints the file (it holds keys)."""
    path = os.path.join(ROOT, ".env")
    for k, v in values.items():
        if any(c in f"{k}{v}" for c in "\r\n"):
            raise ValueError(f"{k}: a value for .env cannot hold a line break")
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    seen = set()
    for i, line in enumerate(lines):
        k = line.split("=", 1)[0]
        if k in values:
            lines[i] = f"{k}={values[k]}"
            seen.add(k)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    # owner only from the start (it holds keys), not after a moment of the umask's default
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    if platform.system() != "Windows":
        os.chmod(path, 0o600)


def sh(cmd: list) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def plist(hour: int, minute: int) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
  <dict>
    <key>Label</key><string>{LABEL}</string>
    <key>ProgramArguments</key>
    <array><string>/usr/bin/python3</string><string>{SCRIPT}</string><string>run</string></array>
    <key>StartCalendarInterval</key><dict><key>Hour</key><integer>{hour}</integer><key>Minute</key><integer>{minute}</integer></dict>
    <key>StandardOutPath</key><string>{os.path.join(ROOT, "logs", "backup.stdout")}</string>
    <key>StandardErrorPath</key><string>{os.path.join(ROOT, "logs", "backup.stderr")}</string>
  </dict>
</plist>
"""


def schedule(hour: int, minute: int) -> str:
    system = platform.system()
    if system == "Darwin":
        agent = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
        with open(agent, "w") as fh:
            fh.write(plist(hour, minute))
        uid = str(os.getuid())
        sh(["launchctl", "bootout", f"gui/{uid}/{LABEL}"])
        r = sh(["launchctl", "bootstrap", f"gui/{uid}", agent])
        return f"launchd agent {agent}, daily at {hour:02d}:{minute:02d}" + (f" ({r.stderr.strip()})" if r.returncode else "")
    if system == "Windows":
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")    # no console window popping up at night
        exe = exe if os.path.exists(exe) else sys.executable
        r = sh(["schtasks", "/Create", "/F", "/TN", TASK, "/SC", "DAILY", "/ST", f"{hour:02d}:{minute:02d}",
                "/TR", f'"{exe}" "{SCRIPT}" run'])
        return f"scheduled task {TASK}, daily at {hour:02d}:{minute:02d}" + ("" if r.returncode == 0 else f" (FAILED: {r.stderr.strip()})")
    line = f"{minute} {hour} * * * {sys.executable} {SCRIPT} run  # {LABEL}"
    old = [l for l in sh(["crontab", "-l"]).stdout.splitlines() if LABEL not in l]
    subprocess.run(["crontab", "-"], input="\n".join(old + [line]) + "\n", text=True)
    return f"crontab line, daily at {hour:02d}:{minute:02d}"


def unschedule() -> str:
    system = platform.system()
    if system == "Darwin":
        agent = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
        sh(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
        if os.path.exists(agent):
            os.remove(agent)
        return "launchd agent removed"
    if system == "Windows":
        sh(["schtasks", "/Delete", "/F", "/TN", TASK])
        return f"scheduled task {TASK} removed"
    old = [l for l in sh(["crontab", "-l"]).stdout.splitlines() if LABEL not in l]
    subprocess.run(["crontab", "-"], input="\n".join(old) + "\n", text=True)
    return "crontab line removed"


def scheduled() -> bool:
    system = platform.system()
    if system == "Darwin":
        return sh(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"]).returncode == 0
    if system == "Windows":
        return sh(["schtasks", "/Query", "/TN", TASK]).returncode == 0
    return LABEL in sh(["crontab", "-l"]).stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    g.add_argument("--check", action="store_true")
    ap.add_argument("--dir", default=None, help="backup folder outside Docker (default ~/.memex/backups)")
    ap.add_argument("--time", default=None, help="daily time HH:MM, local (default 03:17)")
    ap.add_argument("--keep", type=int, default=None, help="days of backups to keep (default 14)")
    a = ap.parse_args()
    if a.check:
        files = sorted(f for f in os.listdir(backup.backup_dir()) if f.endswith(".snapshot.gz")) \
            if os.path.isdir(backup.backup_dir()) else []
        print(f"backups {'scheduled' if scheduled() else 'NOT scheduled'} (.env LESSONS_BACKUP={backup.env('LESSONS_BACKUP', 'off')}), "
              f"folder {backup.backup_dir()}, {len(files)} files" + (f", newest {files[-1]}" if files else ""))
        return 0
    if a.disable:
        set_env({"LESSONS_BACKUP": "off"})
        print(unschedule() + "; existing backups kept in " + backup.backup_dir())
        return 0
    when = a.time or backup.env("LESSONS_BACKUP_TIME", "03:17")
    hour, minute = (int(x) for x in when.split(":"))
    values = {"LESSONS_BACKUP": "on", "LESSONS_BACKUP_TIME": f"{hour:02d}:{minute:02d}",
              "LESSONS_BACKUP_DIR": a.dir or backup.env("LESSONS_BACKUP_DIR", "~/.memex/backups"),
              "LESSONS_BACKUP_KEEP": str(a.keep or int(backup.env("LESSONS_BACKUP_KEEP", "14")))}
    set_env(values)
    os.environ.update(values)                 # this process reads the new values below
    print(schedule(hour, minute))
    rc = backup.run()
    print("first backup " + ("ok" if rc == 0 else "FAILED: see logs/backup.log"))
    return rc


if __name__ == "__main__":
    sys.exit(main())
