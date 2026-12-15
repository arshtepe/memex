"""Secrets out of text before it is stored or shown to another session: auto-written notes carry raw prompt text,
and loom's jobs board shows other sessions' commands. Standard library only (the hooks' Python 3.9 too).
"""
from __future__ import annotations

import re

REDACTIONS = [
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[redacted jwt]"),
    # sk- keys may hold ':' and '.': LM Studio's are sk-lm-<id>:<secret>, and the colon once let one through into a note
    (re.compile(r"\b(sk-[A-Za-z0-9_:.-]{16,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"), "[redacted key]"),
    (re.compile(r"(?i)\b([A-Z_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PWD)[A-Z_]*)\s*[=:]\s*\S+"), r"\1=[redacted]"),
    (re.compile(r"(?i)\bpassword\s+for\s+\S+\s*:\s*\S+"), "password for [redacted]"),
    (re.compile(r"\b[A-Za-z0-9+/]{60,}={0,2}\b"), "[redacted blob]"),
]


def redact(text: str) -> str:
    for rx, repl in REDACTIONS:
        text = rx.sub(repl, text)
    return text
