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


PASTED = re.compile(r"<pasted_content[^>]*>.*?(?:</pasted_content[^>]*>|\Z)", re.S)
# "answer first", "just answer for now": about the one reply it was typed with, not something still in force
ONE_REPLY = re.compile(r"\W*(?:(?:ok|okey|okay|please|just|jsut|but)\W+)*answer(?:\s+(?:first|only|for now))+\W*", re.I)


def _plain(s: str) -> str:
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def own_words(found: list[tuple[str, int]], replies: list[str]) -> list[str]:
    """Of the (sentence, number of assistant replies before it) pairs, the ones that are the user's own standing words.

    People paste the assistant's text back to ask about it, often with no paste tag, and its sentences then read as
    instructions: 2026-12-21, 4 of 6 "CONSTRAINTS IN FORCE" lines in one handoff were such quotes. A sentence of 25+
    characters that an earlier reply already contains is a quote. Replayed 2026-12-22 on two weeks of transcripts:
    16 of 189 sentences were pasted or quoted, and none of the 16 was an instruction."""
    keep = [(s, n) for s, n in found if not ONE_REPLY.fullmatch(s)]
    if not any(n and len(_plain(s)) >= 25 for s, n in keep):
        return [s for s, _ in keep]
    parts, ends, size = [], [], 0
    for r in replies:
        parts.append(_plain(r) + " ")
        size += len(parts[-1])
        ends.append(size)
    said = "".join(parts)
    return [s for s, n in keep if not (n and len(_plain(s)) >= 25 and said.find(_plain(s), 0, ends[n - 1]) >= 0)]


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
