"""What the agent knows about one incident while it works on it."""
from __future__ import annotations

from dataclasses import dataclass, field


class Lineage:
    """Which assets exist and what feeds what."""

    def __init__(self, data: dict):
        self.nodes = {n["id"]: n for n in data["nodes"]}
        self.edges = [(e["from"], e["to"]) for e in data["edges"]]

    def meta(self, n) -> dict:
        return self.nodes.get(n, {})

    def parents(self, n):
        return [a for a, b in self.edges if b == n]

    def children(self, n):
        return [b for a, b in self.edges if a == n]

    def _walk(self, n, step):
        out, todo = [], [n]
        while todo:
            for x in step(todo.pop(0)):
                if x not in out:
                    out.append(x)
                    todo.append(x)
        return out

    def ancestors(self, n):
        return self._walk(n, self.parents)

    def descendants(self, n):
        return self._walk(n, self.children)

    def is_(self, n, kind) -> bool:
        return self.meta(n).get("type") == kind

    def source_of(self, n):
        return next((p for p in self.parents(n) if self.is_(p, "source")), None)

    def path(self, a, b) -> list[str]:
        """Shortest route downstream from a to b."""
        came, todo = {a: None}, [a]
        while todo:
            cur = todo.pop(0)
            for c in self.children(cur):
                if c not in came:
                    came[c] = cur
                    todo.append(c)
        if b not in came:
            return [a] if a == b else [a, b]
        out = [b]
        while came[out[-1]] is not None:
            out.append(came[out[-1]])
        return out[::-1]

    def in_order(self, assets) -> list[str]:
        """Upstream first, so jobs can be re-run in a safe order."""
        assets = list(dict.fromkeys(assets))
        return sorted(assets, key=lambda n: (len(self.ancestors(n)), n))


@dataclass
class Fault:
    """One independent place where trouble starts."""
    origin: str                    # first abnormal asset on the way downstream
    table: str                     # the table to look at: the origin, or the first table the origin feeds
    job: str                       # the job that builds that table
    onset: str
    source: str | None = None
    suspects: list = field(default_factory=list)     # the table and what feeds it
    behind_alert: bool = True      # False: broken too, but not what raised the alert


@dataclass
class Case:
    alert: dict
    lineage: Lineage
    as_of: str
    tools: object
    ledger: object
    trace: object
    anomalies: dict = field(default_factory=dict)    # asset -> [Anomaly]
    failures: dict = field(default_factory=dict)     # job -> Rows of unsuccessful runs
    onsets: dict = field(default_factory=dict)       # asset -> time of the first sign
    seen: dict = field(default_factory=dict)         # (asset, metric) -> the lookup that returned its values
    early_signs: list = field(default_factory=list)  # single odd values with nothing wrong before them: too early to call
    look_back_h: int | None = None                   # how far back to look for changes, if an engineer asked for more

    def anomaly(self, asset, prefix, direction=None):
        """First anomaly on an asset whose metric starts with `prefix`."""
        return next((a for a in self.anomalies.get(asset, []) if a.metric.startswith(prefix) and direction in (None, a.direction)), None)
