"""The built-in playbooks. Each one looks for clues for and against one kind of failure.

Every playbook runs on every incident, so the winner has always been compared with the alternatives.
Weights are in natural-log units: +2.5 is a strong clue, +1 a mild one, negative numbers speak against.
"""
from __future__ import annotations

import re
import statistics

from ..config import DIAGNOSE
from ..timeutil import hours_between, shift
from .base import SIGNS, Playbook, first_line, number, register, tidy


def _ticket(c):
    return f", {c['ticket']}" if c.get("ticket") else ""


# ------------------------------------------------------------------------------- data pipeline
@register
class JobResources(Playbook):
    name, failure_class, label = "job_out_of_resources", "pipeline", "Data pipeline failure"
    mechanism = "the job runs out of resources and dies, so the table is not refreshed and everything built on it goes stale"

    def run(self):
        runs = self.runs()
        failed = [r for r in runs if r["status"] == "FAILED"]
        if not failed:
            self.against(runs, f"All {len(runs)} recent runs of {self.fault.job} finished, so it is not dying", 2.5)
            return self.h
        self.support(runs, f"{len(failed)} of {len(runs)} recent runs of {self.fault.job} failed, the first at {failed[0]['start_ts']}", 1.0,
                     failed[0]["start_ts"], [failed[0]["start_ts"], "FAILED"])
        if re.search(SIGNS["oom"], failed[0]["error"] or "", re.I):
            self.support(runs, f"The error says it ran out of memory: \"{failed[0]['error'][:120]}\"", 2.0, failed[0]["start_ts"], [failed[0]["error"][:60]])
        elif self.error_now()[2]:
            self.against(runs, f"The error is not about resources: \"{(failed[0]['error'] or 'no message')[:100]}\"", 1.5)
        logs = self.logs("oom")
        if logs:
            self.support(logs, f"{len(logs)} out-of-memory lines in the log, for example: {first_line(logs)}", 1.0, logs[0][:20], [logs[0][:60]])
        log, hits = self.changes("resource")
        for c in hits:
            old, new = number(c["old"]), number(c["new"])
            cut = old is not None and new is not None and new < old
            self.support(log, f"{c['key']} was changed from {c['old']} to {c['new']} at {c['ts']} ({c['file']}{_ticket(c)})", 2.5 if cut else 0.8, c["ts"], [c["key"], c["ts"]])
            self.because(f"setting {c['key']} was {'cut' if cut else 'changed'} from {c['old']} to {c['new']}", c["ts"], kind="config", **_ref(c))
        if hits:
            self.strange_error()
        elif logs:
            self._peers("resource")
        elif not self.error_now()[2]:
            self.no_sign(logs, f"Neither the log nor the change log of {self.fault.job} mentions memory or other resources", 1.0)
        return self.h

    def _peers(self, kind):
        odd = self.differs_from_peers(kind)
        if odd:
            rows, key, usual, actual = odd
            self.support(rows, f"No change record, but {key} is {tidy(actual)} here while the other jobs use {tidy(usual)}", 1.5, quotes=[key])
            self.because(f"setting {key} is {tidy(actual)} instead of the usual {tidy(usual)} (no change record found)", None, kind="credential" if re.search("credential|secret|account_key", key, re.I) else "config",
                         file=f"configs/{self.fault.job}.json", key=key, old=usual, new=actual, undocumented=True)
        self.missing(f"a record of who or what changed {self.fault.job}")


@register
class JobSchedule(Playbook):
    name, failure_class, label = "job_not_scheduled", "pipeline", "Data pipeline failure"
    mechanism = "the job is no longer started, so the table is not refreshed and nothing reports an error"
    _peers = JobResources._peers

    def run(self):
        runs = self.runs(before_h=30)
        starts = [r["start_ts"] for r in runs]
        if len(starts) >= 4:
            usual = statistics.median(hours_between(a, b) for a, b in zip(starts, starts[1:]))
            silent = hours_between(starts[-1], self.case.as_of)
            if silent > 1.5 * usual:
                self.support(runs, f"{self.fault.job} has not started since {starts[-1]}, although it normally runs every {usual * 60:.0f} minutes", 2.5, starts[-1], [starts[-1]])
            else:
                self.against(runs, f"{self.fault.job} still starts on schedule (last run {starts[-1]})", 3.0)
                return self.h
        elif runs.unavailable:
            self.missing(f"{runs.system} could not be read ({runs.unavailable})")
        else:
            self.missing(f"enough run history for {self.fault.job} to know its schedule")
        log, hits = self.changes("schedule")
        for c in hits:
            self.support(log, f"{c['key']} was changed from {c['old']} to {c['new']} at {c['ts']} ({c['file']}{_ticket(c)})", 2.5, c["ts"], [c["key"], c["ts"]])
            self.because(f"setting {c['key']} was changed from {c['old']} to {c['new']}", c["ts"], kind="config", **_ref(c))
        if not hits and self.h.supporting:
            self._peers("schedule")
        return self.h


# ------------------------------------------------------------------------------- schema
@register
class SchemaChange(Playbook):
    name, failure_class, label = "schema_change", "schema", "Schema or data-contract change"
    mechanism = "the job no longer finds the column it expects, writes empty values, and joins further down drop those rows"

    def run(self):
        lo, hi = self.window()
        empty = {a.metric.split(".", 1)[1] for a in self.case.anomalies.get(self.fault.table, []) if a.metric.startswith("null_rate.") and a.direction == "up"}
        looked, broke = [], False
        for asset in sorted(self.fault.suspects, key=lambda a: self.case.lineage.is_(a, "source")):      # tables first
            history = self.tools.schema_history(asset)
            looked.append(history)
            for before, after in zip(history, history[1:]):
                if not lo <= after["ts"] <= hi:
                    continue
                old, new = _columns(before), _columns(after)
                gone, added = sorted(set(old) - set(new)), sorted(set(new) - set(old))
                retyped = sorted(c for c in set(old) & set(new) if old[c] and new[c] and old[c] != new[c])
                if not gone and not retyped:
                    self.support(history, f"{asset} only gained columns {added} at {after['ts']}, which is harmless", 0.0, after["ts"], [after["ts"]])
                    continue
                swap = f"column {gone[0]} was replaced by {added[0]}" if len(gone) == len(added) == 1 else f"columns {', '.join(gone)} disappeared" + (f" and {', '.join(added)} appeared" if added else "")
                what = " and ".join(([swap] if gone else []) + [f"column {c} changed type from {old[c]} to {new[c]}" for c in retyped])
                self.support(history, f"The schema of {asset} changed at {after['ts']}: {what}", 3.0, after["ts"], [after["ts"], *(gone or retyped)[:1]])
                if not broke:
                    broke = True
                    self.h.location = asset
                    self.because(f"{what} in {asset}", after["ts"], kind="schema", asset=asset, gone=gone, added=added,
                                 types={c: [old[c], new[c]] for c in retyped}, consumer=self.fault.table)
                hit = empty & set(gone + retyped)
                if hit:
                    col = sorted(hit)[0]
                    a = self.case.anomaly(self.fault.table, f"null_rate.{col}")
                    self.support(self.case.seen[self.fault.table, a.metric], f"{a.current:.0%} of {self.fault.table}.{col} is empty since {a.onset}, the same column that changed", 2.5, a.onset, [a.onset])
        if not broke:
            self.against(looked, f"No breaking schema change on {', '.join(self.fault.suspects)} between {lo} and {hi}", 2.5)
        logs = self.logs("schema")
        if logs:
            self.support(logs, f"{len(logs)} log lines about a missing or mistyped column, for example: {first_line(logs)}", 1.5, logs[0][:20], [logs[0][:60]])
        return self.h


def _breaks(before, after) -> bool:
    """Did a column disappear or change its type? Extra columns do no harm."""
    old, new = _columns(before), _columns(after)
    return bool(set(old) - set(new)) or any(old[c] and new[c] and old[c] != new[c] for c in set(old) & set(new))


def _columns(version) -> dict:
    cols = version["columns"]
    return cols if isinstance(cols, dict) else {c: None for c in cols}


# ------------------------------------------------------------------------------- access and connectivity
@register
class AccessDenied(Playbook):
    name, failure_class, label = "access_denied", "auth", "Authentication, permissions or connectivity"
    mechanism = "the job is refused access, so it moves no data and everything built on it goes stale"
    _peers = JobResources._peers

    def run(self):
        logs = self.logs("auth", "permission")
        before = self.tools.search_logs(self.fault.job, f"{SIGNS['auth']}|{SIGNS['permission']}", until=shift(self.fault.onset, hours=-1))
        if logs:
            self.support(logs, f"{len(logs)} access errors in the log since the trouble began ({len(before)} before), for example: {first_line(logs)}",
                         3.0 if not before else 1.0, logs[0][:20], [logs[0][:60]])
        else:
            self.no_sign(logs, f"No access errors in the log of {self.fault.job}", 3.0)
        runs = self.runs()
        failed = [r for r in runs if r["status"] == "FAILED" and re.search(f"{SIGNS['auth']}|{SIGNS['permission']}", r["error"] or "", re.I)]
        if failed:
            self.support(runs, f"{len(failed)} runs of {self.fault.job} failed with an access error since {failed[0]['start_ts']}", 1.0, failed[0]["start_ts"], [failed[0]["start_ts"]])
        log, hits = self.changes("access")
        for c in hits:
            iam = "role" in c["key"].lower() or "iam" in c["file"].lower()
            self.support(log, f"{'Permission' if iam else 'Credential'} {c['key']} was changed from {tidy(c['old'])} to {tidy(c['new'])} at {c['ts']} ({c['file']}{_ticket(c)})", 2.5, c["ts"], [c["ts"]])
            self.because(f"permission {c['key'].split(':')[0]} of {self.fault.job} was {c['new']}" if iam else f"credential of {self.fault.job} was switched from {tidy(c['old'])} to {tidy(c['new'])}",
                         c["ts"], kind="permission" if iam else "credential", **_ref(c))
        if hits:
            self.strange_error()
        if logs and not hits:
            self._peers("access")
            self.missing("the cloud provider's access audit log (an expired or revoked key does not show up in our change log)")
        return self.h


@register
class Connectivity(Playbook):
    name, failure_class, label = "no_connection", "auth", "Authentication, permissions or connectivity"
    mechanism = "the job cannot reach the other system over the network, so no data arrives"

    def run(self):
        logs = self.logs("network")
        if logs:
            self.support(logs, f"{len(logs)} connection errors in the log, for example: {first_line(logs)}", 2.5, logs[0][:20], [logs[0][:60]])
        else:
            self.no_sign(logs, f"No connection errors in the log of {self.fault.job}", 2.5)
        runs = self.runs()
        failed = [r for r in runs if r["status"] == "FAILED" and re.search(SIGNS["network"], r["error"] or "", re.I)]
        if failed:
            self.support(runs, f"{len(failed)} runs of {self.fault.job} failed with a connection error since {failed[0]['start_ts']}", 1.0, failed[0]["start_ts"], [failed[0]["start_ts"]])
        log, hits = self.changes("network")
        for c in hits:
            self.support(log, f"Network rule {c['key']} was changed from {c['old']} to {c['new']} at {c['ts']} ({c['file']}{_ticket(c)})", 2.5, c["ts"], [c["ts"]])
            self.because(f"network rule {c['key']} was {c['new']}", c["ts"], kind="config", **_ref(c))
        if hits:
            self.strange_error()
        if logs and not hits:
            self.missing("firewall and network change history outside our change log")
        return self.h


# ------------------------------------------------------------------------------- external APIs
@register
class RateLimit(Playbook):
    name, failure_class, label = "api_rate_limit", "api", "API failure, rate limit or dependency"
    mechanism = "we send more requests than the partner allows, it rejects part of them, and only some of the data is loaded"
    _peers = JobResources._peers

    def run(self):
        _source_health(self)
        logs = self.logs("rate_limit")
        if logs:
            self.support(logs, f"{len(logs)} \"too many requests\" replies in the log, for example: {first_line(logs)}", 2.5, logs[0][:20], [logs[0][:60]])
        else:
            self.no_sign(logs, f"No rate-limit replies in the log of {self.fault.job}", 2.5)
        runs = self.runs()
        partial = [r for r in runs if r["status"] == "PARTIAL"]
        if partial:
            self.support(runs, f"{len(partial)} runs of {self.fault.job} loaded only part of the data since {partial[0]['start_ts']}", 0.8, partial[0]["start_ts"], ["PARTIAL"])
        log, hits = self.changes("rate")
        for c in hits:
            old, new = number(c["old"]), number(c["new"])
            up = old is not None and new is not None and new > old
            self.support(log, f"{c['key']} was changed from {c['old']} to {c['new']} at {c['ts']} ({c['file']}{_ticket(c)})", 2.0 if up else 0.5, c["ts"], [c["key"], c["ts"]])
            self.because(f"setting {c['key']} was {'raised' if up else 'changed'} from {c['old']} to {c['new']}", c["ts"], kind="config", **_ref(c))
        if hits:
            self.strange_error()
        if logs and not hits:
            self._peers("rate")
            self.missing("the partner's side of the story (they may have lowered our limit)")
        return self.h


@register
class PartnerOutage(Playbook):
    name, failure_class, label = "partner_outage", "api", "API failure, rate limit or dependency"
    mechanism = "the partner's service is down, so there is nothing to load until it is back"

    def run(self):
        f, line = self.fault, self.case.lineage
        if not f.source:
            self.against(self.tools.lineage(), f"{f.table} does not load from an outside partner", 3.0)
            return self.h
        self.h.location = f.table
        _source_health(self)
        logs = self.logs("vendor_down")
        if logs:
            self.support(logs, f"{len(logs)} server errors from the partner in the log, for example: {first_line(logs)}", 2.5, logs[0][:20], [logs[0][:60]])
        else:
            self.no_sign(logs, f"No server errors from the partner in the log of {f.job}", 2.5)
        meta = line.meta(f.source)
        feed = self.tools.status_feed(since=shift(f.onset, hours=-6))
        notice = [s for s in feed if meta.get("host") in (s.get("provider"), s.get("service")) or s.get("service") == meta.get("system")]
        if notice:
            s = notice[0]
            self.support(feed, f"The partner's status page confirms it since {s['start']}: \"{s['summary']}\"", 2.0, s["start"], [s["start"]])
        elif logs:
            self.missing(f"confirmation from {meta.get('host', f.source)} (their status page shows nothing)")
        if self.h.supporting:
            self.outside_cause(logs)
        sick = self.case.anomaly(f.source, "api_error_rate", "up")
        if logs or notice or (sick and sick.current >= 0.5):
            self.strange_error()
            self.because(f"partner {meta.get('host', f.source)} is failing", (notice[0]["start"] if notice else logs[0][:20] if logs else sick.onset), kind="wait", on=f.source, provider=meta.get("host"), confirmed=bool(notice))
        return self.h


def _source_health(pb):
    """Is the partner's API itself showing more errors or delays?"""
    for a in pb.case.anomalies.get(pb.fault.source, []):
        if a.metric in ("api_error_rate", "api_latency_ms") and a.direction == "up":
            pb.support(pb.case.seen[pb.fault.source, a.metric], f"The partner's API is struggling: {a.describe()}", 1.5, a.onset, [a.onset])


# ------------------------------------------------------------------------------- code and SQL
class _Deployed(Playbook):
    """What was changed in, or deployed to, this job just before it broke?"""
    LIBRARIES = re.compile(r"(?:^|/)(?:requirements[\w.-]*\.txt|constraints\.txt|pyproject\.toml|poetry\.lock|uv\.lock|Pipfile(?:\.lock)?|package(?:-lock)?\.json|pom\.xml|build\.gradle|Dockerfile)$")
    LOGIC = re.compile(r"\b(?:where|join|merge|on|group by|having|filter|distinct|union|drop_duplicates|qualify|status|between|interval)\b|[<>=!]=?", re.I)

    def is_mine(self, code):
        raise NotImplementedError

    def run(self):
        f, code = self.fault, self.case.lineage.meta(self.fault.table).get("code")
        if code and not self.is_mine(code):
            self.against(self.tools.lineage(), f"{f.table} is built by {code}, which is not {self.kind}", 3.0)
            return self.h
        commits, rolled, mine, cleared = self.commits()
        for c, why in cleared[-2:]:
            self.support(commits, f"Commit {c['sha']} \"{c['message'].splitlines()[0]}\" touches this job, but {why}", 0.0, c["ts"], [c["sha"]])
        if not mine:
            lo, hi = self.window(DIAGNOSE["commit_window_before_h"])
            self.against(commits, f"No {'other ' if cleared else ''}commit to {code or f.job} and nothing {'else ' if cleared else ''}deployed to {f.job} between {lo} and {hi} could explain this", 3.0)
        else:
            c = mine[-1]
            title, files = c["message"].splitlines()[0], ", ".join(c["files"])
            self.support(commits, f"Commit {c['sha']} \"{title}\" changed {files} at {c['ts']}", 2.5, c["ts"], [c["sha"], c["ts"]])
            edit = [ln for ln in c.get("diff", "").splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---")) and ln[1:].strip()]
            libs = any(self.LIBRARIES.search(p) for p in c["files"])
            if libs:
                self.support(commits, f"It changes library versions: {'  →  '.join(e[1:].strip() for e in edit[:2])}", 1.5, c["ts"], [edit[0][1:].strip()] if edit else [])
            elif any(self.LOGIC.search(e) for e in edit):
                self.support(commits, f"It changes which rows are kept or matched: {'  →  '.join(e[1:].strip() for e in edit[:2])[:220]}", 1.5, c["ts"], [edit[0][1:].strip()[:50]])
            live = [d for d in rolled if c["sha"] in f"{d.get('version')} {d.get('description')}"]
            if live:
                self.support(rolled, f"It went live on {f.job} at {live[-1]['ts']}, just before the trouble began", 1.0, live[-1]["ts"], [live[-1]["ts"]])
            else:
                self.missing("a deployment record for that commit")
            if len(mine) > 1:
                self.missing(f"proof that the other commit in the same window ({mine[0]['sha']}) plays no part")
            self.because(f"commit {c['sha']} \"{title}\"", c["ts"], kind="commit", sha=c["sha"], message=title, files=c["files"], diff=c.get("diff", ""), libraries=libs)
        runs = self.runs()
        failed = [r for r in runs if r["status"] == "FAILED"]
        if failed and re.search(SIGNS["crash"], failed[0]["error"] or "", re.I):
            self.support(runs, f"{f.job} now crashes: \"{failed[0]['error'][:110]}\"", 1.5, failed[0]["start_ts"], [failed[0]["error"][:50]])
        elif failed and not self.error_now()[2]:
            if mine:
                self.strange_error(1.0)
        elif failed:
            self.against(runs, f"{f.job} stops with an error that is not about its code: \"{(failed[0]['error'] or 'no message')[:100]}\"", 2.5)
        elif not any(r["start_ts"] >= f.onset for r in runs) and not runs.unavailable:
            self.against(runs, f"{f.job} does not even start, so its code cannot be the reason", 2.5)
        elif runs:
            self.support(runs, f"{f.job} still finishes without errors while its output is wrong, which is typical of a logic mistake", 0.8, quotes=["SUCCESS"], specific=False)
        a = self.symptom()
        if a:
            self.support(self.case.seen[f.table, a.metric], f"The output fits a logic change: {a.describe()}", 1.0, a.onset, [a.onset], specific=False)
        return self.h


@register
class SqlDefect(_Deployed):
    name, failure_class, label, kind = "sql_defect", "sql", "SQL or transformation error", "SQL"
    mechanism = "the edited query keeps the wrong rows, and every table built on it inherits the error"

    def is_mine(self, code):
        return code.lower().endswith((".sql", ".sqlx", ".ddl"))

    def symptom(self):
        return self.case.anomaly(self.fault.table, "row_count")


@register
class CodeDefect(_Deployed):
    name, failure_class, label, kind = "code_defect", "code", "Application or framework code defect", "application code"
    mechanism = "the new code produces wrong or no output, and every table built on it inherits the error"

    def is_mine(self, code):
        return not code.lower().endswith((".sql", ".sqlx", ".ddl"))

    def symptom(self):
        return self.case.anomaly(self.fault.table, "duplicate_rate", "up") or self.case.anomaly(self.fault.table, "row_count")


# ------------------------------------------------------------------------------- cloud
@register
class CloudQuota(Playbook):
    name, failure_class, label = "cloud_quota", "gcp", "Cloud service limit or outage"
    mechanism = "the shared cloud quota is used up, so the warehouse rejects the job"

    def run(self):
        onset = self.fault.onset
        usage = self.tools.quota_usage(since=shift(onset, hours=-2))
        full, late, short = [], [], None
        for resource in dict.fromkeys(q["resource"] for q in usage):
            hours = sorted((q for q in usage if q["resource"] == resource), key=lambda q: q["ts"])
            peak = next((q for q in hours if _share(q) >= 0.98), None)
            stretch = hours[max((i + 1 for i, q in enumerate(hours) if _share(q) < 0.98), default=0):]      # without a break until now
            if stretch:
                (full if stretch[0]["ts"] <= shift(onset, hours=1) else late).append(stretch)
            elif peak:
                short = short or peak
        logs = self.logs("quota")
        if full:
            stretch = max(full, key=lambda s: max(map(_share, s)))
            first, worst = stretch[0], max(stretch, key=_share)
            over = _share(worst) >= 1                                                 # at 99% nothing is refused yet
            self.support(usage, f"{first['resource']} {'has been at its limit' if over else 'is nearly used up'} since {first['ts']} ({worst['used']:.0f} of {worst['quota_limit']:.0f}), and the trouble began at {onset}",
                         3.0 if over else 1.5, first["ts"], [first["resource"], first["ts"]])
            self.because(f"cloud quota {first['resource']} was used up", first["ts"], kind="quota", resource=first["resource"], limit=first["quota_limit"])
            self.missing(f"which workload used up {first['resource']} (needs the warehouse's job history)")
            if not logs:
                self.no_sign(logs, f"No quota errors in the log of {self.fault.job}, so the full quota may be a coincidence", 1.0)
                self.strange_error(1.0)
            self.outside_cause(logs)
        elif late:
            self.against(usage, f"{late[0][0]['resource']} was used up only from {late[0][0]['ts']}, after the trouble had begun, so it did not start it", 2.5)
        elif short:
            self.against(usage, f"{short['resource']} was used up for a short while at {short['ts']}, but has had room since, while the trouble goes on", 2.5)
        else:
            self.against(usage, "Every tracked cloud quota had room to spare", 2.5)
        if logs:
            self.support(logs, f"{len(logs)} quota errors in the log, for example: {first_line(logs)}", 2.0, logs[0][:20], [logs[0][:60]])
        return self.h


def _share(q) -> float:
    return q["used"] / q["quota_limit"] if q["quota_limit"] else 0.0


@register
class CloudIncident(Playbook):
    name, failure_class, label = "cloud_incident", "gcp", "Cloud service limit or outage"
    mechanism = "the cloud service itself is failing, so jobs fail through no fault of ours"

    def run(self):
        system = self.case.lineage.meta(self.fault.table).get("system", "")
        feed = self.tools.status_feed(since=shift(self.fault.onset, hours=-6))
        notice = [s for s in feed if s.get("service") and s["service"].lower() in system.lower() and s["start"] <= shift(self.fault.onset, hours=1)]
        if notice:
            s = notice[0]
            self.support(feed, f"{s['provider']} reports a {s['service']} incident in {s['region']} since {s['start']}: \"{s['summary']}\"", 3.0, s["start"], [s["start"]])
            self.because(f"an incident at {s['provider']} ({s['service']}, {s['region']})", s["start"], kind="wait", on=s["service"], provider=s["provider"], confirmed=True)
        else:
            self.against(feed, f"The status page shows no open incident for {system or 'the warehouse'}", 2.5)
        logs = self.logs("cloud_down")
        if logs:
            self.support(logs, f"{len(logs)} errors from the cloud service in the log, for example: {first_line(logs)}", 2.0, logs[0][:20], [logs[0][:60]])
        elif notice:
            self.no_sign(logs, f"No service errors in the log of {self.fault.job}, so the incident may not affect it", 1.0)
            self.strange_error(1.0)
        if notice:
            self.outside_cause(logs)
        return self.h


# ------------------------------------------------------------------------------- source data
@register
class BadSourceData(Playbook):
    name, failure_class, label = "bad_source_data", "data_quality", "Unexpected source data"
    mechanism = "the source sends bad records, they are loaded as they are, and joins further down drop or multiply rows"

    def run(self):
        f = self.fault
        own = next((a for a in self.case.anomalies.get(f.table, []) if a.metric.startswith(("null_rate.", "duplicate_rate")) and a.direction == "up"), None)
        if own and f.source:
            self.support(self.case.seen[f.table, own.metric], f"The bad data is already there where it enters our platform: {own.describe()}", 2.0, own.onset, [own.onset])
        elif own:
            self.against(self.tools.lineage(), f"The bad values first appear in {f.table}, and what feeds it is clean, so they are made here and not at the source", 3.0)
        else:
            seen = [r for (asset, metric), r in self.case.seen.items() if asset == f.table and metric.startswith(("null_rate", "duplicate_rate"))]
            self.against(seen or self.tools.metric_names(f.table), f"No unusual empty or duplicate values in {f.table}", 2.5)
        lo, hi = self.window()
        log, hits = self.changes()
        commits, _, mine, _ = self.commits()
        schemas = [self.tools.schema_history(a) for a in f.suspects]
        touched = [f"commit {c['sha']}" for c in mine] + [c["key"] for c in hits]
        touched += [f"schema of {new['asset']}" for h in schemas for old, new in zip(h, h[1:]) if lo <= new["ts"] <= hi and _breaks(old, new)]
        if touched:
            self.against([log, commits, *schemas], f"Something changed on our side just before: {', '.join(touched[:3])}", 1.5)
        elif own and not log.unavailable and not commits.unavailable:
            self.support([log, commits, *schemas], f"No config, code or schema change that could explain it touched {f.table}, which points to the source", 1.5, system="change log")
        runs = self.runs()
        bad = [r for r in runs if r["status"] != "SUCCESS"]
        if bad:
            self.against(runs, f"{f.job} has unsuccessful runs, while bad data normally loads without errors", 1.5)
        logs = self.logs("data_check")
        if logs:
            self.support(logs, f"{len(logs)} failed data checks in the log, for example: {first_line(logs)}", 1.0, logs[0][:20], [logs[0][:60]])
        if own:
            metric = own.metric
            self.because(f"source {f.source or 'system'} sends {'repeated records' if metric == 'duplicate_rate' else 'records with empty ' + metric.split('.', 1)[1]}", own.onset,
                         kind="quarantine", asset=f.table, column=None if metric == "duplicate_rate" else metric.split(".", 1)[1], duplicates=metric == "duplicate_rate")
            self.missing("confirmation from the owner of the source system")
        return self.h


def _ref(c) -> dict:
    return {k: c.get(k) for k in ("file", "key", "old", "new", "ticket")}
