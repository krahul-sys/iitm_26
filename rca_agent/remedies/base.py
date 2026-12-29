"""Building blocks for a recommendation: exact proposed change, recovery plan, risks, validation and rollback.

A remedy is chosen by *what kind of change broke things* (a setting, a commit, a credential, a schema, a
provider...), so a new playbook usually needs no new remedy. Everything here produces text for a person to
review. There is no code in this package that could carry any of it out.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field

from ..config import REMEDY
from ..detect import Baseline
from ..timeutil import hours_between, shift

KINDS: dict[str, type["Remedy"]] = {}


def handles(*kinds):
    def add(cls):
        for k in kinds:
            KINDS[k] = cls
        return cls
    return add


@dataclass
class Option:
    title: str
    strategy: str                                   # restore | repair | adjust | wait | isolate | contain | investigate | tune alert
    summary: str
    changes: list = field(default_factory=list)     # [{where, what, patch}] — proposals, never applied
    impact: list = field(default_factory=list)      # what carrying it out affects: files, jobs, tables, people
    recovery: list = field(default_factory=list)    # steps to bring the data back
    risks: list = field(default_factory=list)       # [{risk, likelihood, impact, mitigation, evidence}]
    validation: list = field(default_factory=list)  # checks before, during and after
    rollback: dict = field(default_factory=dict)    # {when, how, minutes}
    minutes: int = 0                                # estimated time until the data is right again
    undo: str = ""                                  # how easily this can be undone
    approver: str = ""
    evidence: list = field(default_factory=list)
    target: dict = field(default_factory=dict)      # what exactly would be changed, machine-readable
    id: str = ""
    recommended: bool = False

    def public(self) -> dict:
        return asdict(self)


class Remedy:
    """One instance per fault. `options()` returns the best option first."""

    def __init__(self, case, fault, diagnosis, hypothesis, harm):
        self.case, self.fault, self.diagnosis, self.h, self.harm = case, fault, diagnosis, hypothesis, harm
        self.tools, self.ledger, self.line = case.tools, case.ledger, case.lineage
        self.ref = hypothesis.trigger_ref if hypothesis else {}
        self.owner = self.line.meta(fault.table).get("owner") or "the table's owner"
        self.tables = [t["asset"] for t in harm["tables"]] if harm else [fault.table]
        self._checks = None

    def options(self) -> list[Option]:
        raise NotImplementedError

    def reason(self) -> str:
        """Why the first option is the recommended one."""
        return ""

    # ----------------------------------------------------------------------------------------- facts
    def cite(self, rows, text, ts=None, quotes=()):
        return self.ledger.add("recommend", rows, text, ts=ts, quotes=quotes).id

    @property
    def cause_ids(self):
        return list(self.diagnosis["evidence"])

    def ticket(self):
        """Why was the change made? Undoing it brings that problem back."""
        if not self.ref.get("ticket"):
            return None, None
        rows = self.tools.ticket(self.ref["ticket"])
        if not rows:
            return None, None
        t = rows[0]
        return t, self.cite(rows, f"The change was made on purpose, for {t['id']} \"{t['title']}\": {t['text']}", quotes=[t["id"]])

    def quota_room(self):
        """(share of the quota that is free, evidence id) over the last day; None if unknown."""
        rows = self.tools.quota_usage(since=shift(self.case.as_of, hours=-24))
        if not rows:
            return None, None
        by_name: dict = {}
        for q in rows:
            by_name.setdefault(q["resource"], []).append(q["used"] / q["quota_limit"])
        name, busy = max(((n, sorted(v)[int(0.95 * (len(v) - 1))]) for n, v in by_name.items()), key=lambda x: x[1])
        return max(0.0, 1 - busy), self.cite(rows, f"Cloud quota: {name} was at most {busy:.0%} used over the last 24 hours", quotes=[name])

    def planned_work(self):
        """(events, evidence id) planned on the affected tables in the next two days."""
        rows = self.tools.planned_events()
        soon = [e for e in rows if set(e.get("assets", [])) & set(self.tables) and e["end"] >= self.case.as_of and e["start"] <= shift(self.case.as_of, hours=48)]
        if not soon:
            return [], None
        e = soon[0]
        return soon, self.cite(rows, f"{e['type'].capitalize()} is planned on {', '.join(e['assets'])} from {e['start']} to {e['end']}", e["start"], [e["start"]])

    # ----------------------------------------------------------------------------------------- recovery
    def rerun_minutes(self) -> int:
        """Time to re-run the affected hours, from how long these jobs normally take."""
        total = 0.0
        for n in self.tables:
            rows = self.case.seen.get((n, "job_duration_s")) or []
            normal = statistics.median(v for _, v in rows) if rows else 300
            total += normal / 60 * self.harm["hours"] / REMEDY["parallel_reruns"]
        return max(5, round(total))

    def recovery(self, first_step=None) -> list[str]:
        """Bring back the affected hours, upstream first."""
        span = f"{self.harm['from']} to {self.harm['to']}"
        steps = [first_step] if first_step else []
        how = self.harm["recoverable"]["how"]
        jobs = [self.line.meta(n).get("job") or n for n in self.tables]
        if how == "reload":
            steps.append(f"Load {self.fault.table} again from {self.fault.source} for {span} ({self.harm['hours']} hourly runs of {jobs[0]}).")
        elif how == "resend":
            steps.append(f"Once {self.fault.source or 'the source'} has sent the records again, load {self.fault.table} for {span}.")
        else:
            steps.append(f"Rebuild {self.fault.table} for {span} ({self.harm['hours']} hourly runs of {jobs[0]}).")
        if len(jobs) > 1:
            steps.append(f"Then re-run, in this order: {', '.join(jobs[1:])}.")
        steps.append("Write each hour over the old partition. Do not append, or rows will be counted twice.")
        return steps

    # ----------------------------------------------------------------------------------------- impact of the change
    def effects(self, touches, reload=True, minutes=None) -> list[str]:
        """What happens on the platform if this option is approved."""
        jobs, hours, boards = [self.line.meta(n).get("job") or n for n in self.tables], self.harm["hours"], self.harm["dashboards"]
        out = [f"Changes: {touches}."]
        if reload:
            out.append(f"Load: {hours} hours of {len(jobs)} job{'s' if len(jobs) > 1 else ''} are run again ({hours * len(jobs)} runs, about {self.rerun_minutes()} minutes).")
            out.append(f"Data: the affected hours of {', '.join(self.tables)} are overwritten. Other hours are not touched.")
            if boards:
                out.append(f"Users: {', '.join(boards)} {'keeps' if len(boards) == 1 else 'keep'} showing wrong numbers until the reload is done, then {'corrects itself' if len(boards) == 1 else 'correct themselves'}.")
        if self.harm["owners"]:
            out.append(f"Teams to tell first: {', '.join(self.harm['owners'])}.")
        return out

    # ----------------------------------------------------------------------------------------- risks
    def risk(self, risk, likelihood, impact, mitigation, evidence=None):
        return {"risk": risk, "likelihood": likelihood, "impact": impact, "mitigation": mitigation, "evidence": evidence}

    def common_risks(self, reload=True) -> list[dict]:
        out = []
        if self.diagnosis["confidence_level"] != "HIGH":
            out.append(self.risk(f"The cause may be wrong (confidence {self.diagnosis['confidence']:.0%})", "medium", "medium",
                                 "Do the one-hour trial run first and stop if it does not bring the rows back"))
        if reload:
            free, ev = self.quota_room()
            if free is not None:
                tight = free < REMEDY["quota_headroom"]
                out.append(self.risk(f"Re-running {self.harm['hours']} hours of {len(self.tables)} job{'s' if len(self.tables) > 1 else ''} could use up the cloud quota ({free:.0%} is free)",
                                     "high" if tight else "low", "medium", "Wait until the quota has room, then run 1 hour at a time" if tight
                                     else f"Run at most {REMEDY['parallel_reruns']} hours side by side", ev))
            out.append(self.risk("Rows are counted twice if the reload adds to existing partitions", "low", "high", "Overwrite partitions; the row check after the fix catches duplicates"))
        soon, ev = self.planned_work()
        if soon:
            e = soon[0]
            out.append(self.risk(f"Overlaps with planned {e['type']} from {e['start']} to {e['end']}", "medium", "medium", "Agree on the order with whoever planned it", ev))
        return out

    # ----------------------------------------------------------------------------------------- validation
    def check(self, when, question, pass_if, sql=None, result=None, passes=None, evidence=None, spec=None):
        return {"when": when, "question": question, "pass_if": pass_if, "sql": sql, "result_now": result, "passes_now": passes, "evidence": evidence, "spec": spec}

    def checks_after(self) -> list[dict]:
        """Is it fixed? Each check is run now as well and must fail now, which proves that it can see this incident."""
        if self._checks is not None:
            return self._checks
        out, start, end = [], self.harm["from"], self.harm["to"]
        for t in self.harm["tables"][:4]:
            n = t["asset"]
            if t.get("rows_expected"):
                since = self.case.anomaly(n, "row_count").onset
                tol = REMEDY["rows_tolerance" if hours_between(since, end) >= 3 else "one_hour_tolerance"]         # single hours vary more than sums
                out.append(self.measure(f"Does {n} have its rows back?", n, "row_count", "sum", since, end, t["rows_expected"] * (1 - tol), t["rows_expected"] * (1 + tol)))
            for a in self.case.anomalies.get(n, []):
                if a.metric.startswith(("null_rate.", "duplicate_rate")) and a.direction == "up":
                    what = "duplicate rows" if a.metric == "duplicate_rate" else f"empty {a.metric.split('.', 1)[1]} values"
                    out.append(self.measure(f"Are the {what} in {n} gone?", n, a.metric, "max", a.onset, end, None, REMEDY["bad_value_limit"]))
                elif a.metric == "freshness_min":
                    out.append(self.measure(f"Is {n} up to date again?", n, "freshness_min", "last", start, end, None, REMEDY["freshness_limit_min"]))
        src = self.case.anomaly(self.fault.source, "api_error_rate", "up") if self.fault.source else None
        if src:
            out.append(self.measure(f"Does {self.fault.source} answer normally again?", self.fault.source, "api_error_rate", "last", start, end, None, REMEDY["api_error_limit"]))
        if self.fault.job in self.case.failures or (self.h and self.h.playbook == "job_not_scheduled"):
            out.append(self.runs_ok(self.fault.job))
        self._checks = out[:8]
        return self._checks

    def measure(self, question, asset, metric, how, since, until, low, high):
        spec = {"how": how, "asset": asset, "metric": metric, "since": since, "until": until, "low": low, "high": high}
        rows = self.tools.metric_series(asset, metric, since=since, until=until)
        fine, value = judge(spec, rows)
        small = metric.startswith(("null_rate", "duplicate_rate", "api_error_rate"))
        show = (lambda v: f"{v:.1%}") if small else (lambda v: f"{v:,.0f}")
        unit = " minutes" if metric.endswith("_min") else " rows" if metric == "row_count" else ""
        limit = f"between {show(low)} and {show(high)}{unit}" if low is not None else f"at most {show(high)}{unit}"
        pick, tail = {"sum": "SUM(value)", "max": "MAX(value)", "last": "value"}[how], " ORDER BY ts DESC LIMIT 1" if how == "last" else ""
        sql = f"SELECT {pick} AS result FROM metrics WHERE asset = '{asset}' AND metric = '{metric}' AND ts BETWEEN '{since}' AND '{until}'{tail}"
        ev = self.cite(rows, f"Check run now: {question} {show(value)}{unit}, needs to be {limit}") if value is not None else None
        return self.check("after", question, f"{limit}, for {since} to {until}" if how != "last" else limit, sql, f"{show(value)}{unit}" if value is not None else "no data", fine, ev, spec)

    def runs_ok(self, job):
        since = shift(self.case.as_of, hours=-3)
        spec = {"how": "runs", "job": job, "since": since, "until": self.case.as_of}
        rows = self.tools.job_runs(job, since=since)
        fine, good = judge(spec, rows)
        return self.check("after", f"Does {job} run and succeed again?", "every run in the last 3 hours succeeded, and there were at least 2",
                          f"SELECT status, COUNT(*) AS runs FROM job_runs WHERE job = '{job}' AND start_ts >= '{since}' GROUP BY status",
                          f"{good} of {len(rows)} runs succeeded" if rows else "no runs at all", fine,
                          self.cite(rows, f"Check run now: {good} of {len(rows)} runs of {job} in the last 3 hours succeeded"), spec)

    def trial_hour(self):
        """Try the fix on a single hour before touching the rest."""
        n = self.fault.table
        rows = self.case.seen.get((n, "row_count"))
        if not rows:
            return []
        bad = next((a for a in self.case.anomalies.get(n, []) if a.metric.startswith(("null_rate.", "duplicate_rate")) and a.direction == "up"), None)
        if bad:
            what = "duplicate rows" if bad.metric == "duplicate_rate" else f"empty {bad.metric.split('.', 1)[1]} values"
            return [self.check("trial", f"Re-run only {self.harm['from']} into a copy of {n}. Are the {what} gone?", f"at most {REMEDY['bad_value_limit']:.0%} {what}")]
        cut = max(1, len(rows) - 48)
        normal = Baseline("row_count", rows[:cut]).at(self.harm["from"])[0]
        tol = REMEDY["one_hour_tolerance"]
        return [self.check("trial", f"Re-run only {self.harm['from']} into a copy of {n}. Is the row count normal?", f"between {normal * (1 - tol):,.0f} and {normal * (1 + tol):,.0f} rows (normal is about {normal:,.0f})")]

    def quota_check(self):
        free, ev = self.quota_room()
        if free is None:
            return []
        return [self.check("before", "Is there room in the cloud quota for the reload?", f"at least {REMEDY['quota_headroom']:.0%} free", None, f"{free:.0%} free", free >= REMEDY["quota_headroom"], ev)]

    # ----------------------------------------------------------------------------------------- options every remedy can offer
    def contain(self) -> Option:
        boards = self.harm["dashboards"]
        shown = ", ".join(boards) if boards else "everything built on it"
        return Option(
            "Contain it for now", "contain", f"Change nothing in the pipeline yet. Mark {shown} as out of date and hold publishing, so nobody decides on wrong numbers.",
            changes=[{"where": shown, "what": "Show a notice", "patch": f"Data since {self.harm['from']} is wrong or incomplete. We are working on it."}],
            impact=[f"Changes: only the notice on {shown}.", f"Users: they see that the numbers are out of date. The numbers themselves stay wrong.", f"Teams to tell first: {', '.join(self.harm['owners']) or self.owner}."],
            recovery=["None. The data stays wrong until one of the other options is approved."],
            risks=[self.risk("The incident goes on and the gap grows", "high", "medium", self.harm["if_nothing_is_done"])],
            validation=[self.check("after", f"Is the notice visible on {shown}?", "yes")],
            rollback={"when": ["The data is right again"], "how": ["Remove the notice"], "minutes": 5},
            minutes=0, undo="at once", approver=f"Owner of {self.fault.table} ({self.owner})", evidence=[t["evidence"] for t in self.harm["tables"] if t.get("evidence")][:2],
            target={"kind": "contain", "assets": boards})


def judge(spec, rows) -> tuple[bool, float | None]:
    """Does a check pass on these rows? Used now, by the agent, and later by whoever validates the fix."""
    if spec["how"] == "runs":
        good = sum(r["status"] == "SUCCESS" for r in rows)
        return len(rows) >= 2 and good == len(rows), good
    values = [v for _, v in rows]
    if not values:
        return False, None
    value = {"sum": sum, "max": max, "last": lambda v: v[-1]}[spec["how"]](values)
    return (spec["low"] is None or value >= spec["low"]) and (spec["high"] is None or value <= spec["high"]), value


# --------------------------------------------------------------------------------------------- writing patches
def setting_patch(file, key, now, then) -> str:
    """A diff for one line of a JSON settings file."""
    line = lambda v: f"  {json.dumps(key)}: {json.dumps(v)}"                             # noqa: E731
    return f"--- a/{file}\n+++ b/{file}\n-{line(now)}\n+{line(then)}"


def reverse_patch(diff: str) -> str:
    """Turn a diff around, so that applying it undoes the commit."""
    out, removed, added = [], [], []

    def flush():
        out.extend("-" + x for x in added)
        out.extend("+" + x for x in removed)
        removed.clear()
        added.clear()
    for ln in diff.splitlines():
        if ln.startswith(("--- ", "+++ ", "diff ", "index ")):
            flush()
            out.append(ln)
        elif ln.startswith("-"):
            removed.append(ln[1:])
        elif ln.startswith("+"):
            added.append(ln[1:])
        else:
            flush()
            out.append(ln)
    flush()
    return "\n".join(out)


def hours_since(ts, now) -> float:
    return round(hours_between(ts, now), 1)
