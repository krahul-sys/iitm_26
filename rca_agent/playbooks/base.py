"""Playbook framework: one plugin per failure class. Add a new class by subclassing
`Playbook` and decorating it with @register. Nothing here knows about specific incidents."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

FMT = "%Y-%m-%dT%H:%M:%SZ"
REGISTRY: list[type["Playbook"]] = []

# error signature families (generic, vendor-agnostic)
SIG = {
    "oom": r"out ?of ?memory|OutOfMemory|exceeded memory|memory limit|killed.*memory|heap space",
    "auth": r"\b401\b|unauthori[sz]ed|invalid_grant|permission denied|access denied|token expired|credential|forbidden(?!.*quota)",
    "rate_limit": r"\b429\b|too many requests|rate.?limit|throttl",
    "quota": r"quota exceeded|exceeded quota|resource.?exhausted|rateLimitExceeded",
    "schema": r"not found in|missing column|no such column|unknown column|schema (v\d|change|mismatch)|KeyError|cannot cast",
    "dq": r"dq_check|not_null|uniqueness|expectation failed|data quality",
}


def register(cls):
    REGISTRY.append(cls)
    return cls


def t(s: str) -> datetime:
    return datetime.strptime(s, FMT)


def shift(s: str, **kw) -> str:
    return (t(s) + timedelta(**kw)).strftime(FMT)


@dataclass
class Hypothesis:
    playbook: str
    failure_class: str
    domain: str
    statement: str = ""
    location: str | None = None
    trigger: str | None = None
    trigger_ts: str | None = None
    mechanism: str = ""
    llr: float = 0.0
    evidence: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    remediation: list[str] = field(default_factory=list)
    posterior: float = 0.0

    def add(self, ev):
        self.llr += ev.weight
        if ev.id not in self.evidence:
            self.evidence.append(ev.id)


class Playbook:
    name = "base"
    failure_class = "unknown"
    domain = "Unknown"

    def __init__(self, tools, ledger, ctx):
        self.tools, self.ledger, self.ctx = tools, ledger, ctx
        self.h = Hypothesis(self.name, self.failure_class, self.domain)

    # helpers ---------------------------------------------------------------
    def ev(self, summary, weight, ts=None, data=None, source=None):
        stance = "supports" if weight > 0 else ("contradicts" if weight < 0 else "context")
        e = self.ledger.add(self.tools.last_call, self.tools.audit.calls[-1]["tool"], source or self.tools.audit.calls[-1]["tool"],
                            summary, stance, weight, self.name, ts, data)
        self.h.add(e)
        return e

    def window(self, before_h=8, after_h=1):
        on = self.ctx.onset
        return shift(on, hours=-before_h), shift(on, hours=after_h)

    def errors(self, job, family, since=None):
        since = since or shift(self.ctx.onset, hours=-1)
        return self.tools.search_logs(job, SIG[family], since=since)

    def run(self) -> Hypothesis:
        raise NotImplementedError
