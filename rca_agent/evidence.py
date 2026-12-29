"""Evidence ledger. A claim can only be made by adding it here, together with the lookups it came from.

`verify()` re-checks every cited item: the lookups must exist, and the exact strings the claim relies on
(a commit id, a timestamp, a log line) must be present in what those lookups returned.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field


@dataclass
class Evidence:
    id: str
    calls: list[str]            # lookups this came from
    system: str                 # which system it came from, e.g. "logs"; used to judge independence
    text: str
    weight: float = 0.0         # + supports, - contradicts, 0 context
    hypothesis: str | None = None
    ts: str | None = None
    quotes: list[str] = field(default_factory=list)   # must appear in the lookup's result
    specific: bool = True       # points to this cause in particular, not just a symptom many causes share

    def public(self) -> dict:
        return asdict(self)


class Ledger:
    def __init__(self, trace):
        self.items: dict[str, Evidence] = {}
        self.trace = trace

    def add(self, stage, rows, text, weight=0.0, hypothesis=None, ts=None, quotes=(), system=None, specific=True) -> Evidence:
        """`rows` is the lookup result (or a list of results) that shows this."""
        sources = rows if isinstance(rows, list) and rows and hasattr(rows[0], "call_id") else [rows]
        for e in self.items.values():
            if e.text == text and e.hypothesis == hypothesis:
                return e
        e = Evidence(f"E{len(self.items) + 1:02d}", [s.call_id for s in sources], system or sources[0].system, text,
                     weight, hypothesis, ts, [q for q in quotes if q], specific)
        self.items[e.id] = e
        self.trace.add("evidence", stage, text, id=e.id, calls=e.calls, system=e.system, weight=weight, hypothesis=hypothesis)
        return e

    def verify(self, ids, audit) -> dict:
        problems = []
        for i in ids:
            e = self.items.get(i)
            if e is None:
                problems.append(f"{i}: not in the ledger")
                continue
            results = [audit.results.get(c) for c in e.calls]
            if any(r is None for r in results):
                problems.append(f"{i}: cites a lookup that never ran")
                continue
            blob = "\n".join(results)
            problems += [f"{i}: '{q[:60]}' was not in the lookup result" for q in e.quotes if json.dumps(q, ensure_ascii=False)[1:-1] not in blob]
        return {"cited": len(ids), "verified": len(ids) - len({p.split(":")[0] for p in problems}), "problems": problems}
