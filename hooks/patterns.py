"""Regexes shared by the hooks. Import-safe: no side effects, no stdin."""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import re

# Prompts that are about to do something worth a guardrail.
RISK = re.compile(r"\b(gcloud|gsutil|bq |bigquery|firebase|firestore|psql|cloud-sql-proxy|terraform|"
                  r"deploy|deployment|rollout|growthbook|merge|rebase|force[- ]push|git push|tag\b|"
                  r"prod|production|testflight|app ?store|play console|migration|drizzle|"
                  r"secret|api ?key|\.env|token|keystore|delete|drop |truncate|greptile|"
                  r"simulator|xcodebuild|archive|release build)\b", re.I)

# Instructions that stay in force after they are said, and that compaction drops first.
CONSTRAINT = re.compile(
    r"((?:^|[.!?;\n])[^.!?;\n]*\b(?:"
    r"don'?t\s+(?:run|touch|change|fix|deploy|push|delete|commit|merge|use|read|load|modify|update)|"
    r"do not\s+(?:run|touch|change|fix|deploy|push|delete|commit|merge|use|read|load)|"
    r"never\s+(?:run|touch|read|load|use|test|push|commit)|"
    r"read[- ]only|only read|"
    r"answer\s+(?:first|only|for now)|"
    r"but don'?t|"
    r"until\s+(?:i|we)\s+(?:say|confirm|approve|check)|"
    r"i switched to\s+(?:prod|production|dev)|"
    r"stop (?:it|them|the)|"
    r"keep as it is|"
    r"do not touch"
    r")\b[^.!?;\n]*)", re.I)


# The user asking that a chat not be kept ("don't save this chat to memory", "don't remember this", "off the
# record"). Automatic writers (the handoff note) skip the session when any of the user's own prompts says it.
NO_SAVE = re.compile(
    r"\b(?:don'?t|do not|never)\s+(?:save|store|record|remember|keep|write)\b[^.!?\n]{0,40}?"
    r"(?:\b(?:this|it|that|these|chat|conversation|session)\b|\b(?:to|in|into)\s+(?:the\s+)?memory\b)|"
    r"\b(?:not|no)\s+(?:to\s+)?(?:save|store|record)\b[^.!?\n]{0,20}\bmemory\b|"
    r"\boff the record\b", re.I)


def no_save_requested(text: str) -> bool:
    return bool(NO_SAVE.search(text or ""))


def constraints_in(text: str, limit: int = 3) -> list[str]:
    out = []
    for m in CONSTRAINT.finditer(text or ""):
        s = m.group(1).strip(" .;\n")
        # Skip text the user pasted back from a previous reply: those are quotes, not new instructions.
        if s.endswith(":") or s.lstrip().startswith(("-", "*", "|", ">")):
            continue
        if 8 < len(s) < 300 and s not in out:
            out.append(s)
    return out[:limit]
