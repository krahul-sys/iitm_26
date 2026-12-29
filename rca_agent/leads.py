"""Leads for a failure that no playbook explains: what does the log say now that it never said before?

Times, numbers, ids and masked values are blanked out, so that lines saying the same thing look the same. A kind of
line that was never there before and has come back again and again since the trouble started is a lead. A lead is not a
cause: the diagnosis stays "not explained" until a person has looked. This works without a language model; if one is
switched on, it gets these lines as a starting point (see llm.py).
"""
from __future__ import annotations

import re

from .config import LEADS
from .timeutil import hours_between, shift

_HEAD = re.compile(r"^\S+\s+(?:(?:DEBUG|INFO|NOTICE|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\b\s*)?(?:\[[^\]]*\]\s*)?", re.I)
_BLANKS = [(r"\[[A-Z]+#[0-9a-f]+\]", " "), (r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d)?Z?)?", " "), (r"\b(?=[0-9a-f]*\d)[0-9a-f]{6,}\b", " "), (r"\d+(?:[.,:]\d+)*", " ")]


def message(line: str) -> str:
    """The line without its time, level and job name."""
    return _HEAD.sub("", str(line), count=1).strip()


def shape(line: str) -> str:
    text = message(line)
    for pattern, blank in _BLANKS:
        text = re.sub(pattern, blank, text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip().lower()


def _fixed_part(line: str) -> str:
    """The longest stretch of the message that does not change from one line to the next."""
    text = message(line)
    for pattern, _ in _BLANKS:
        text = re.sub(pattern, "\0", text, flags=re.I)
    return max((part.strip() for part in text.split("\0")), key=len, default="")


def from_log(case, fault) -> list[dict]:
    """New kinds of line in the log of the job where the trouble starts, most persistent first."""
    if not fault.job:
        return []
    tools, start = case.tools, shift(fault.onset, hours=-1)
    now = tools.search_logs(fault.job, ".", since=start)
    usual = {shape(x) for x in tools.search_logs(fault.job, ".", since=shift(start, hours=-24), until=shift(start, seconds=-1))}
    kinds: dict[str, list[str]] = {}
    for line in now:
        if shape(line) and shape(line) not in usual:
            kinds.setdefault(shape(line), []).append(line)
    hours = max(1, int(hours_between(fault.onset, case.as_of)) + 1)
    found = []
    for lines in sorted(kinds.values(), key=lambda x: (-len({ln[:13] for ln in x}), x[0]))[:LEADS["look_closer_at"]]:
        part = _fixed_part(lines[0])
        if len(part) < LEADS["min_words_length"]:
            continue
        before = tools.search_logs(fault.job, re.escape(part), since=shift(start, hours=-24 * LEADS["days_before"]), until=shift(start, seconds=-1))
        since = tools.search_logs(fault.job, re.escape(part), since=start)
        seen = len({ln[:13] for ln in since})
        if before or seen < min(2, hours) or seen / hours < LEADS["share_of_hours"]:
            continue
        words = message(since[0])[:200]
        text = f"New in the log of {fault.job}, in {seen} of the {hours} hours since the trouble started and never in the {LEADS['days_before']} days before: \"{words}\""
        clue = case.ledger.add("diagnose", [since, before], text, ts=since[0][:20], quotes=[words[:80]], system="logs")
        found.append({"what": f"The job started to write a line it never wrote before, in {seen} of {hours} hours.", "where": fault.job, "quote": words, "cites": [clue.id, since.call_id],
                      "check": f"Ask the owner of {fault.job} what this line means, and compare an hour with it to an hour without it.", "found_by": "log comparison"})
        if len(found) == LEADS["max"]:
            break
    return found
