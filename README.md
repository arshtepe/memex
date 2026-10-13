# memex

Long-term memory for Claude Code. It remembers how you like to work, what went wrong before, and what is true about
your machines and projects, and it brings the right pieces into every new session. It runs on your own computer, macOS
or Windows, and two computers can share one memory.

## Get started

Paste this into Claude Code:

```text
Set up the memex memory system for Claude Code on this machine. Clone https://github.com/arshtepe/memex into
~/.memex/memex (on Windows %USERPROFILE%\.memex\memex) unless it is already there, then read
docs/SETUP.md from it and follow it to the end on your own: ask me its questions in one message, then do every step and
run every check yourself. Never print secrets, merge into my existing Claude Code config instead of replacing it, and
ask me before installing any software.
```

Claude Code clones this repo, asks you a few questions, and sets up the rest.

## What you get

- Every session starts knowing your standing rules and what you were in the middle of.
- When you correct Claude, the lesson is saved, so the next session does not repeat the mistake.
- Before a risky step, such as a push or a deploy, the session is reminded of your rules for it.
- Several Claude sessions can work at once without stepping on each other's files.
- If you want, it learns from your past sessions on day one.

## Good to know

Your memories stay on your machines. It needs Docker and Python 3, and setup checks both. How it works inside is in
[AGENTS.md](AGENTS.md).

Setup offers a daily backup of the memory to a compressed file outside Docker (`tools/install_backup.py`), so a broken
Docker disk does not take your memories with it. Restore with `python3 tools/backup.py restore <file> --yes`.
