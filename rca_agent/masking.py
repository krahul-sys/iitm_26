"""Masking of secrets, credentials and personal data.

Applied at the tool boundary: every value a data source returns goes through `Masker.mask` before the
agent, the evidence ledger, the trace, a report or a language model can see it. Raw values are never kept.

A masked value becomes a tag such as `[EMAIL#3fa1]`. The same value always gets the same tag inside one
incident, so an engineer can still see that two log lines mention the same account. Tags are salted per
incident, so they cannot be used to follow a person from one incident to the next.
"""
from __future__ import annotations

import hashlib
import re

# Fields that name a person. Packages identify a change by commit, ticket and time, not by who made it.
PERSON_FIELDS = {"author", "committer", "user", "username", "changed_by", "approved_by", "assignee", "reporter",
                 "actor", "requested_by", "contact"}

_TAGGED = r"(?!\[[A-Z_]+#[0-9a-f]{4}\])"      # do not mask something that is already masked


def _luhn(text: str) -> bool:
    digits = [int(c) for c in text if c.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        d = d * 2 if i % 2 else d
        total += d - 9 if d > 9 else d
    return total % 10 == 0


_D = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
      [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
      [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
      [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_P = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
      [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
      [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def _verhoeff(text: str) -> bool:
    """Checksum used by Aadhaar numbers, so ordinary 12-digit ids are left alone."""
    c = 0
    for i, ch in enumerate(reversed([x for x in text if x.isdigit()])):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


# (tag, pattern, group to mask, extra check). Order matters: specific formats come before general ones.
RULES = [
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), 0, None),
    ("TOKEN", re.compile(r"\beyJ[\w-]{6,}\.[\w-]{6,}(?:\.[\w-]+)?"), 0, None),                      # JWT
    ("SECRET", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0, None),                              # AWS key id
    ("SECRET", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), 0, None),                                   # Google API key
    ("SECRET", re.compile(r"\b(?:gh[pousr]_|github_pat_)[0-9A-Za-z_]{20,}"), 0, None),              # GitHub
    ("SECRET", re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"), 0, None),                             # Slack
    ("SECRET", re.compile(r"\b(?:sk-[0-9A-Za-z_-]{16,}|(?:sk|pk|rk)_(?:live|test)_[0-9A-Za-z]{10,})"), 0, None),
    ("TOKEN", re.compile(r"(?i)\b(?:bearer|basic)\s+(" + _TAGGED + r"[A-Za-z0-9._~+/=-]{10,})"), 1, None),
    ("SECRET", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s:/@]+:(" + _TAGGED + r"[^\s@/]+)@"), 1, None),  # URL password
    ("SECRET", re.compile(r"(?i)\b(?:password|passwd|pwd|passphrase)\b[\"']?\s*[=:]\s*[\"']?(" + _TAGGED + r"[^\s\"',;&]+)"), 1, None),
    ("SECRET", re.compile(r"(?i)(?:secret|api[_-]?key|access[_-]?key|auth[_-]?token|token|client[_-]?secret|private[_-]?key)"
                          r"[\"']?\s*[=:]\s*[\"']?(" + _TAGGED + r"(?=[^\s\"',;&]*\d)[^\s\"',;&]{8,})"), 1, None),
    ("PERSON", re.compile(r"(?i)\b(?:co-authored-by|signed-off-by|reviewed-by|reported-by)\s*:\s*(" + _TAGGED + r"[^<\n\[]+?)\s*(?=<|\[|$|\n)"), 1, None),
    ("PERSON", re.compile(r"(?i)\b(?:customer_name|full_name|first_name|last_name|contact_name|cardholder)\b[\"']?\s*[=:]\s*[\"']?(" + _TAGGED + r"[^\"',;|\n]+)"), 1, None),
    ("ADDRESS", re.compile(r"(?i)\b(?:address|street|delivery_address)\b[\"']?\s*[=:]\s*[\"']?(" + _TAGGED + r"[^\"';|\n]+)"), 1, None),
    ("BIRTH_DATE", re.compile(r"(?i)\b(?:dob|date_of_birth|birth_date)\b[\"']?\s*[=:]\s*[\"']?(" + _TAGGED + r"[^\s\"',;|]+)"), 1, None),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), 0, None),
    ("CARD", re.compile(r"(?<![\d.])\d(?:[ -]?\d){12,18}(?![\d.])"), 0, _luhn),
    ("GOV_ID", re.compile(r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)"), 0, _verhoeff),              # Aadhaar
    ("GOV_ID", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), 0, None),                                     # PAN (India)
    ("GOV_ID", re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])"), 0, None),                       # SSN (US)
    ("PHONE", re.compile(r"(?<![\w.])\+\d{1,3}[ -]?(?:\(?\d{2,5}\)?[ -]?){2,4}\d{2,4}(?![\w])"), 0, None),
    ("PHONE", re.compile(r"(?<![\w.-])(?:\(\d{3}\) ?|\d{3}-)\d{3}-\d{4}(?![\w-])"), 0, None),
    ("PHONE", re.compile(r"(?<![\w.-])[6-9]\d{9}(?![\w.])"), 0, None),                              # Indian mobile
    ("IP", re.compile(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\w.])"), 0, None),
]


class Masker:
    def __init__(self, salt: str = ""):
        self.salt = salt
        self.found: dict[str, set[str]] = {}
        self._people: dict[str, str] = {}
        self._people_rx = None

    def tag(self, kind: str, raw: str) -> str:
        digest = hashlib.sha256(f"{self.salt}|{raw.strip().lower()}".encode()).hexdigest()[:4]
        self.found.setdefault(kind, set()).add(digest)
        return f"[{kind}#{digest}]"

    def learn_person(self, name: str) -> str:
        """Remember a person seen in a structured field, so the same name is also masked in free text."""
        name = name.strip()
        if not name or name.startswith("["):
            return name
        if name not in self._people:
            self._people[name] = self.tag("PERSON", name)
            names = sorted(self._people, key=len, reverse=True)
            self._people_rx = re.compile(r"(?<![\w.])(?:" + "|".join(map(re.escape, names)) + r")(?![\w])")
        return self._people[name]

    def text(self, s: str) -> str:
        for kind, rx, group, check in RULES:
            def repl(m, kind=kind, group=group, check=check):
                raw = m.group(group)
                if check and not check(raw):
                    return m.group(0)
                whole, start = m.group(0), m.start(group) - m.start(0)
                return whole[:start] + self.tag(kind, raw) + whole[start + len(raw):]
            s = rx.sub(repl, s)
        if self._people_rx:
            s = self._people_rx.sub(lambda m: self._people[m.group(0)], s)
        return s

    def mask(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: (self.learn_person(v) if k in PERSON_FIELDS and isinstance(v, str) else self.mask(v))
                    for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self.mask(v) for v in value) if type(value) in (list, tuple) else [self.mask(v) for v in value]
        return value

    def summary(self) -> dict[str, int]:
        """How many different values were masked, by kind."""
        return {k: len(v) for k, v in sorted(self.found.items())}
