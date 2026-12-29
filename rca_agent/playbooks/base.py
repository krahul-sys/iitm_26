"""Playbook framework: one small class per kind of failure.

To teach the agent a new failure class, subclass `Playbook`, decorate it with `@register`, and give it a
remedy in `rca_agent/remedies`. Nothing else has to change. A playbook knows how a *kind* of failure looks;
it never knows about a particular incident, table or job.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config import DIAGNOSE
from ..timeutil import shift

REGISTRY: list[type["Playbook"]] = []

# How different products word the same problem.
SIGNS = {
    "oom": r"out ?of ?memory|OutOfMemory|exceeded (?:the )?memory|memory limit|heap space|cannot allocate memory|\boom\b|oomkilled|"
           r"exit(?:ed)?(?: with)?(?: code| status)?:? 137|MemoryError|resources exceeded|SIGKILL|allotted memory|memory (?:pressure|quota)|unable to allocate",
    "auth": r"\b401\b|unauthori[sz]ed|invalid[_ ]grant|authentication (?:failed|error)|(?:invalid|expired|rejected|unknown) (?:credentials?|api key|key|token|password)|"
            r"(?:credentials?|token|key) (?:was |were |is |are |has |have )?(?:rejected|expired|invalid|revoked|not recogni[sz]ed)|login (?:failed|denied)|expired ?token|"
            r"signature.{0,40}(?:does ?n[o']t match|mismatch|invalid)|invalid.{0,12}signature|(?:incorrect|wrong|bad) (?:username|user name|password|credentials?)|(?:password|authentication).{0,20}fail|invalid credentials",
    "permission": r"access[_ ]denied|permission[_ ]denied|does not have .{0,60}(?:permission|access|privilege)|missing required role|not (?:authori[sz]ed|allowed) to|forbidden(?!.*quota)|insufficient (?:privileges?|permissions?|scopes?)|no (?:permission|privileges?) (?:to|on|for)",
    "network": r"timed? ?out|connection refused|could not connect|no route to host|unreachable|name or service not known|could not resolve|ECONNREFUSED|ETIMEDOUT|handshake fail|"
               r"(?:couldn't|cannot|can't|failed to|unable to) (?:connect|reach|resolve)|connect ?timeout|unknown ?host|no such host|max retries exceeded",
    "rate_limit": r"\b429\b|too many requests|rate.?limit|throttl|slow ?down\b|request.?limit|(?:reduce|lower) (?:your )?request rate|(?:calls|requests) per (?:second|minute)|rate exceeded",
    "vendor_down": r"\b50[0234]\b|\b52[0-7]\b|bad gateway|service unavailable|gateway time-?out|internal server error|server is down|upstream (?:connect )?error|closed connection|remote disconnected|remote end closed",
    "quota": r"quota (?:exceeded|exhausted|reached)|exceeded .{0,40}(?:quota|limit)|resource[_ ]?exhausted|out of quota|(?:usage|project|slot|query|account|service|concurrency|capacity|cpu) (?:limit|maximum).{0,30}(?:reached|exceeded)",
    "cloud_down": r"backendError|internal error|(?:currently |temporarily )(?:unavailable|degraded)|service unavailable|\b503\b|(?:please )?try again|retry(?:ing)? the job|\bUNAVAILABLE\b",
    "schema": r"(?:column|field|name)\b.{0,60}\bnot found|missing (?:column|field)|no such (?:column|field)|un(?:known|recogni[sz]ed) (?:column|field|name)|"
              r"(?:column|field) .{0,60}does not exist|invalid identifier|cannot (?:be )?cast|type mismatch|(?:could not|cannot|failed to) (?:be )?(?:cast|convert|parse|resolve)[^/]*(?:column|field|name|type|null)|KeyError|"
              r"schema (?:change|mismatch)|(?:column|field) .{0,60}cannot be resolved|unresolved[_ ]column|invalid input syntax|bad \w+ value|is not recogni[sz]ed|contract failed|missing in definition|expecting \w+ for field",
    "data_check": r"dq_check|not_null|data quality|contains NULL|duplicate values|uniqueness|expectation .{0,20}failed|constraint .{0,30}(?:failed|violat)|failure in test|expect_column|missing_percent|duplicate_count|unique_",
    "crash": r"Traceback|TypeError|AttributeError|ImportError|ModuleNotFound|NullPointer|NoSuchMethod|ClassNotFound|segmentation fault|unhandled exception|ValueError|RecursionError|SyntaxError|\bpanic:|runtime error|cannot import|unexpected keyword|binary incompatib",
}
KEYS = {
    "resource": r"mem|cpu|executor|worker|machine|disk|heap|timeout",
    "schedule": r"schedule|cron|paused|enabled|interval|active",
    "access": r"credential|secret|token|key|service.?account|password|role|iam|grant|polic",
    "network": r"egress|ingress|firewall|allow|vpc|subnet|dns|proxy|network|route",
    "rate": r"concurren|parallel|qps|rate|page_size|batch|threads|pool",
    "harmless": r"retr(?:y|ies)|log_?level|verbos|comment|owner|label|description|notif|contact",   # cannot break a job by itself
}
GOOD_RUNS = 3          # a change that was live for this many good runs did not set off the trouble


def register(cls):
    REGISTRY.append(cls)
    return cls


@dataclass
class Hypothesis:
    playbook: str
    failure_class: str
    label: str
    location: str | None = None
    trigger: str | None = None              # what set it off, in words
    trigger_ts: str | None = None
    trigger_ref: dict = field(default_factory=dict)   # the record behind it, used to write the exact fix
    mechanism: str = ""
    clues: list = field(default_factory=list)         # Evidence, for and against
    missing: list[str] = field(default_factory=list)
    probability: float = 0.0

    @property
    def supporting(self):
        return [e for e in self.clues if e.weight > 0]

    @property
    def against(self):
        return [e for e in self.clues if e.weight < 0]

    @property
    def systems(self) -> set[str]:
        return {e.system for e in self.supporting}

    @property
    def score(self) -> float:
        """Clues from one system are not independent: the strongest counts in full, the rest at a discount."""
        by_system: dict[str, list[float]] = {}
        for e in self.supporting:
            by_system.setdefault(e.system, []).append(e.weight)
        up = sum(max(ws) + DIAGNOSE["same_system_discount"] * (sum(ws) - max(ws)) for ws in by_system.values())
        return up + sum(e.weight for e in self.against)


class Playbook:
    name = "base"
    failure_class = "unknown"
    label = "Unknown"
    mechanism = ""

    def __init__(self, case, fault):
        self.case, self.fault, self.tools = case, fault, case.tools
        self.h = Hypothesis(self.name, self.failure_class, self.label, location=fault.table, mechanism=self.mechanism)

    def run(self) -> Hypothesis:
        """Look for clues for and against. Override this."""
        raise NotImplementedError

    # -- clues
    def support(self, rows, text, weight, ts=None, quotes=(), system=None, specific=True):
        self.h.clues.append(self.case.ledger.add("investigate", rows, text, weight, self.name, ts, quotes, system, specific))

    def against(self, rows, text, weight):
        """Only counts if the source could be read. Not being able to look is not a clue."""
        for r in rows if isinstance(rows, list) and rows and hasattr(rows[0], "call_id") else [rows]:
            if r.unavailable:
                return self.missing(f"{r.system} could not be read ({r.unavailable})")
        self.h.clues.append(self.case.ledger.add("investigate", rows, text, -abs(weight), self.name))

    def missing(self, text):
        if text not in self.h.missing:
            self.h.missing.append(text)

    def because(self, text, ts=None, **ref):
        self.h.trigger, self.h.trigger_ts, self.h.trigger_ref = text, ts, ref

    # -- lookups most playbooks need
    def window(self, before=None):
        t = self.fault.onset
        before = max(before or DIAGNOSE["change_window_before_h"], self.case.look_back_h or 0)
        return shift(t, hours=-before), shift(t, hours=DIAGNOSE["window_after_h"])

    def runs(self, before_h=2):
        return self.tools.job_runs(self.fault.job, since=shift(self.fault.onset, hours=-before_h))

    def logs(self, *signs):
        return self.tools.search_logs(self.fault.job, "|".join(SIGNS[s] for s in signs), since=shift(self.fault.onset, hours=-1))

    def good_runs_since(self, ts) -> int:
        """How many hours of normal results came between this change and the start of the trouble?"""
        runs = self.tools.job_runs(self.fault.job, since=shift(self.fault.onset, hours=-36))
        good = sum(ts < r["start_ts"] < self.fault.onset and r["status"] == "SUCCESS" for r in runs)
        values = next((rows for (asset, metric), rows in self.case.seen.items() if asset == self.fault.table and metric == "row_count"), [])
        return max(good, sum(ts < t < self.fault.onset for t, _ in values))      # everything before the onset was normal

    def error_now(self):
        """(lookup, the message the job fails with since the trouble began, do we recognise its wording?)"""
        runs, since = self.runs(), shift(self.fault.onset, hours=-1)
        failing = [r for r in runs if r["status"] != "SUCCESS" and r["start_ts"] >= since and r.get("error")]
        source, text = runs, failing[0]["error"] if failing else None
        if runs.unavailable or (text is None and not runs):
            source = self.tools.search_logs(self.fault.job, r"\b(?:ERROR|FATAL|CRITICAL)\b", since=since)
            text = str(source[0])[20:] if source else None
        return source, text, text is None or any(re.search(rx, text, re.I) for rx in SIGNS.values())

    def no_sign(self, logs, text, weight):
        """The log shows no sign of this cause. That says little if the job fails with a message we cannot read."""
        _, error, known = self.error_now()
        if error and not known:
            self.against(logs, f"{text}, but it does fail with a message we do not recognise", 0.5)
        else:
            self.against(logs, text, weight)

    def strange_error(self, weight=1.5):
        """The job began to fail, with an unfamiliar message, right when the trouble began. Counts only next to a matching trigger."""
        rows, error, known = self.error_now()
        if error and not known:
            self.support(rows, f"{self.fault.job} fails since then with a message we do not recognise: \"{error.strip()[:110]}\"", weight, self.fault.onset, [error.strip()[:50]], specific=False)
            self.missing("what the job's error message means: we do not recognise its wording")

    def outside_cause(self, seen_in_log):
        """The cause seems to lie outside our platform. Did anything on our side change for this job shortly before?
        If not, that fits. If so, that change is the simpler explanation, unless the log names the outside problem."""
        log, hits = self.changes()
        commits, _, mine, _ = self.commits()
        touched = [f"{c['key']} at {c['ts']}" for c in hits] + [f"commit {c['sha']} at {c['ts']}" for c in mine]
        if touched:
            self.against([log, commits], f"We changed something on our side just before ({', '.join(touched[:2])})", 0.5 if seen_in_log else 1.5)
        elif not log.unavailable:
            self.support(log, f"Nothing on our side changed for {self.fault.job} in the 12 hours before", 1.0, specific=False)

    def commits(self):
        """(commits, deployments, suspects, cleared) for this job. `cleared` holds (commit, why it cannot be the cause)."""
        code = self.case.lineage.meta(self.fault.table).get("code")
        lo, hi = self.window(DIAGNOSE["commit_window_before_h"])
        rolled = self.tools.deployments(since=lo, until=hi, service=self.fault.job)
        commits = self.tools.commits(since=lo, until=hi)
        shipped = " ".join(f"{d.get('version')} {d.get('description')}" for d in rolled)
        suspects, cleared = [], []
        for c in commits:
            if not (code and code in c["files"]) and c["sha"] not in shipped:
                continue
            live = [d["ts"] for d in rolled if c["sha"] in f"{d.get('version')} {d.get('description')}"]
            good = self.good_runs_since(live[0] if live else c["ts"])
            if cosmetic(c.get("diff", "")):
                cleared.append((c, "it only changes comments or layout"))
            elif good >= GOOD_RUNS:
                cleared.append((c, f"it was live for {good} good runs before the trouble began"))
            else:
                suspects.append(c)
        return commits, rolled, suspects, cleared

    def changes(self, kind=None):
        """(lookup, records) from the change log that touch this job, table or source, shortly before the trouble began.
        Settings that cannot break a job, and changes that ran well for a while, are left out."""
        lo, hi = self.window()
        rows = self.tools.changes(since=lo, until=hi)
        host = self.case.lineage.meta(self.fault.source).get("host") if self.fault.source else None
        names = [re.escape(n) for n in (self.fault.job, self.fault.table, self.fault.source, host) if n]
        mine = re.compile(r"(?<![\w-])(?:" + "|".join(names) + r")(?![\w-])")
        what = lambda c: mine.sub("", c["key"])                      # without names: a job called "routes" is not a network route     # noqa: E731
        hits = [c for c in rows if mine.search(f"{c['file']} {c['key']} {c.get('old')} {c.get('new')}") and not re.search(KEYS["harmless"], what(c), re.I)]
        hits = [c for c in hits if (not kind or re.search(KEYS[kind], what(c), re.I)) and self.good_runs_since(c["ts"]) < GOOD_RUNS]
        if kind and len(hits) > 1:
            self.missing(f"proof that the earlier change in the same window ({hits[0]['key']} at {hits[0]['ts']}) plays no part")
        return rows, hits

    def differs_from_peers(self, kind):
        """No change record? Compare the job's current settings with those of the other jobs. (lookup, key, usual, actual)"""
        mine = self.tools.job_config(self.fault.job)
        if not mine:
            return None
        others = [self.tools.job_config(m["job"]) for m in self.case.lineage.nodes.values() if m.get("job") and m["job"] != self.fault.job]
        others = [o[0] for o in others if o]
        for key, value in mine[0].items():
            if not re.search(KEYS[kind], key, re.I) or key in ("job", "target"):
                continue
            generic = lambda v, job: str(v).replace(str(job), "*")                      # noqa: E731
            peers = [generic(o[key], o.get("job")) for o in others if key in o]
            usual = max(set(peers), key=peers.count) if peers else None
            if usual is not None and peers.count(usual) >= 0.7 * len(peers) >= 2 and generic(value, self.fault.job) != usual:
                raw = next(o[key] for o in others if key in o and generic(o[key], o.get("job")) == usual)
                return mine, key, raw if not isinstance(raw, str) else raw.replace(next(o["job"] for o in others if o.get(key) == raw), self.fault.job), value
        return None


_COMMENT = re.compile(r"(?:#|--|//).*$|/\*.*?\*/")


def cosmetic(diff: str) -> bool:
    """True if a diff changes only comments, spacing or blank lines."""
    side = {"-": [], "+": []}
    for ln in diff.splitlines():
        if ln[:1] in side and not ln.startswith(("---", "+++")):
            text = re.sub(r"\s+", "", _COMMENT.sub("", ln[1:]))
            if text:
                side[ln[0]].append(text)
    return bool(diff.strip()) and side["-"] == side["+"]


def tidy(value) -> str:
    """Shorten values like secrets/job/versions/4 for reading."""
    m = re.search(r"/versions?/(\w+)$", str(value))
    return f"version {m.group(1)}" if m else str(value)


def number(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def first_line(rows, n=150) -> str:
    return str(rows[0])[:n]
