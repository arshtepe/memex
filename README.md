<p align="center">
  <img src="docs/images/banner.svg" alt="memex: long-term memory for AI agents" width="100%">
</p>

Long-term memory for AI coding agents. It remembers how you like to work, what went wrong before, and what is true
about your machines and projects, and it brings the right pieces into every new session. It runs on your own
computer, macOS or Windows, and two computers can share one memory. It works with Claude Code directly, and through
[loom](https://github.com/arshtepe/loom), the entry point for coding agents, also with OpenAI Codex, GitHub Copilot
and Google Antigravity.

## Get started

Paste this into Claude Code:

```text
Set up the memex memory system for Claude Code on this machine. Clone https://github.com/arshtepe/memex into
~/.memex/memex (on Windows %USERPROFILE%\.memex\memex) unless it is already there, then read
docs/SETUP.md from it and follow it to the end on your own: ask me its questions in one message, then do every step and
run every check yourself. Never print secrets, merge into my existing Claude Code config instead of replacing it, and
ask me before installing any software.
```

It clones this repo, asks you a few questions, and sets up the rest.

## What you get

- Every session starts knowing your standing rules and what you were in the middle of.
- When you correct the agent, the lesson is saved, so the next session does not repeat the mistake.
- Before a risky step, such as a push or a deploy, the session is reminded of your rules for it.
- With loom, several sessions can work at once without stepping on each other's files.
- If you want, it learns from your past sessions on day one.

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/how-it-works-dark.svg">
  <img src="docs/images/how-it-works-light.svg" alt="memex sends rules and memories to the agent session at session start, on every prompt and before a push or deploy; your corrections come back as lessons" width="100%">
</picture>

Memories live in a small server on your computer. Hooks in the agent ask it what applies at each step and save what
you teach it. Details are in [AGENTS.md](AGENTS.md).

## Good to know

Picking memories with Claude Haiku over the API needs thinking on: give the model an `effort` (`--effort` in
`tools/selector_models.py`). Without it, Haiku answered "nothing applies" on most prompts and missed rules it had in
front of it.

It needs Docker and Python 3; setup checks both. Your memories stay on your machines, and setup offers a daily
compressed backup outside Docker. Restore with `python3 tools/backup.py restore <file> --yes`.

Something not working? `python3 tools/diag_export.py` writes a diagnostic log you can send: counts, decisions and
memory ids only, with repo and session names replaced by hashes, never your prompts or memories. See
[docs/diagnostics.md](docs/diagnostics.md).
