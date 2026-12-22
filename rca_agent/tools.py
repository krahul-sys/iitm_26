"""
Read-only investigation tools + evidence ledger.

Each tool call is audited (call id C###). Anything the agent later uses as evidence is
registered in the ledger (E##) with a pointer to the call that produced it, so every
claim in the diagnosis can be traced to data that was actually retrieved.

`PlatformTools` talks to a snapshot directory (the simulator output). To point the agent at
real systems, implement the same methods against BigQuery INFORMATION_SCHEMA, Cloud Logging,
Cloud Monitoring, GitHub and your config store, using read-only credentials.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, asdict
from typing import Any

from .readonly import AuditTrail, ReadOnlyDB, ReadOnlyViolation, Timer, read_text


@dataclass
class Evidence:
    id: str
    call_id: str
    tool: str
    source: str
    summary: str
    stance: str          # supports | contradicts | context
    weight: float        # log-likelihood-ratio contribution
    hypothesis: str | None = None
    ts: str | None = None
    data: Any = None


class Ledger:
    def __init__(self):
        self.items: dict[str, Evidence] = {}

    def add(self, call_id, tool, source, summary, stance="context", weight=0.0, hypothesis=None, ts=None, data=None) -> Evidence:
        # identical facts are stored once
        for e in self.items.values():
            if e.summary == summary and e.hypothesis == hypothesis:
                return e
        e = Evidence(f"E{len(self.items) + 1:02d}", call_id, tool, source, summary, stance, weight, hypothesis, ts, data)
        self.items[e.id] = e
        return e

    def for_hyp(self, h):
        return [e for e in self.items.values() if e.hypothesis == h]

    def to_list(self):
        return [{k: v for k, v in asdict(e).items() if k != "data"} for e in self.items.values()]


class PlatformTools:
    """All methods are reads. There is intentionally no method that mutates any system."""

    READ_ONLY = True

    def __init__(self, root: str, audit: AuditTrail | None = None):
        self.root = root
        self.audit = audit or AuditTrail()
        self.db = ReadOnlyDB(os.path.join(root, "platform.db"))
        self._lineage = None
        self.last_call = None

    def close(self):
        """Release the read-only DB handle (Windows cannot delete an open file)."""
        self.db.close()

    # ------------------------------------------------------------------ plumbing
    def _call(self, tool, args, fn):
        with Timer() as t:
            out = fn()
        n = len(out) if hasattr(out, "__len__") else 1
        self.last_call = self.audit.record(tool, args, n, t.ms)
        return out

    def _json(self, name, default=None):
        p = os.path.join(self.root, name)
        return json.loads(read_text(p)) if os.path.exists(p) else default

    # ------------------------------------------------------------------ alert / meta
    def get_alert(self):
        return self._call("get_alert", {}, lambda: self._json("alert.json"))

    def platform_meta(self):
        return self._call("platform_meta", {}, lambda: self._json("platform_meta.json", {}))

    # ------------------------------------------------------------------ metrics
    def list_metrics(self, asset):
        return self._call("list_metrics", {"asset": asset}, lambda: [r["metric"] for r in self.db.query(
            "SELECT DISTINCT metric FROM metrics WHERE asset = ? ORDER BY metric", (asset,))])

    def metric_series(self, asset, metric, since=None, until=None):
        q = "SELECT ts, value FROM metrics WHERE asset = ? AND metric = ?"
        p = [asset, metric]
        if since:
            q += " AND ts >= ?"; p.append(since)
        if until:
            q += " AND ts <= ?"; p.append(until)
        return self._call("metric_series", {"asset": asset, "metric": metric, "since": since, "until": until},
                          lambda: [(r["ts"], r["value"]) for r in self.db.query(q + " ORDER BY ts", tuple(p))])

    # ------------------------------------------------------------------ jobs / logs
    def job_runs(self, job, since=None):
        q, p = "SELECT run_id, job, asset, start_ts, end_ts, status, error FROM job_runs WHERE job = ?", [job]
        if since:
            q += " AND start_ts >= ?"; p.append(since)
        return self._call("job_runs", {"job": job, "since": since}, lambda: self.db.query(q + " ORDER BY start_ts", tuple(p)))

    def search_logs(self, job, pattern, since=None, until=None, limit=200):
        def run():
            p = os.path.join(self.root, "logs", f"{job}.log")
            if not os.path.exists(p):
                return []
            rx = re.compile(pattern, re.I)
            out = []
            for line in read_text(p).splitlines():
                t = line.split(" ", 1)[0]
                if since and t < since or until and t > until:
                    continue
                if rx.search(line):
                    out.append(line)
            return out[:limit]
        return self._call("search_logs", {"job": job, "pattern": pattern, "since": since, "until": until}, run)

    # ------------------------------------------------------------------ change history
    def config_changes(self, since=None, until=None, job=None):
        def run():
            rows = self._json("config_history.json", [])
            return [c for c in rows if (not since or c["ts"] >= since) and (not until or c["ts"] <= until)
                    and (not job or c["file"].endswith(f"/{job}.json"))]
        return self._call("config_changes", {"since": since, "until": until, "job": job}, run)

    def read_config(self, job):
        return self._call("read_config", {"job": job}, lambda: self._json(f"configs/{job}.json", {}))

    def commits(self, since=None, until=None, path=None):
        def run():
            rows = self._json("repo_commits.json", [])
            return [c for c in rows if (not since or c["ts"] >= since) and (not until or c["ts"] <= until)
                    and (not path or any(f == path for f in c["files"]))]
        return self._call("commits", {"since": since, "until": until, "path": path}, run)

    def deployments(self, since=None, service=None):
        q, p = "SELECT * FROM deployments WHERE 1=1", []
        if since:
            q += " AND ts >= ?"; p.append(since)
        if service:
            q += " AND service = ?"; p.append(service)
        return self._call("deployments", {"since": since, "service": service}, lambda: self.db.query(q + " ORDER BY ts", tuple(p)))

    def schema_history(self, asset):
        return self._call("schema_history", {"asset": asset}, lambda: [
            {**r, "columns": json.loads(r["columns"])} for r in
            self.db.query("SELECT asset, version, ts, columns FROM schemas WHERE asset = ? ORDER BY version", (asset,))])

    # ------------------------------------------------------------------ infra
    def quota_usage(self, since=None):
        q, p = "SELECT ts, resource, used, quota_limit FROM quota_usage", []
        if since:
            q += " WHERE ts >= ?"; p.append(since)
        return self._call("quota_usage", {"since": since}, lambda: self.db.query(q + " ORDER BY ts", tuple(p)))

    def planned_events(self):
        return self._call("planned_events", {}, lambda: self._json("calendar.json", []))

    def past_incidents(self):
        return self._call("past_incidents", {}, lambda: self._json("past_incidents.json", []))

    # ------------------------------------------------------------------ lineage
    def _lin(self):
        if self._lineage is None:
            self._lineage = self._json("lineage.json")
        return self._lineage

    def node(self, asset):
        return self._call("lineage_node", {"asset": asset}, lambda: next((n for n in self._lin()["nodes"] if n["id"] == asset), {}))

    def parents(self, asset):
        return self._call("lineage_parents", {"asset": asset}, lambda: [e["from"] for e in self._lin()["edges"] if e["to"] == asset])

    def upstream(self, asset):
        def run():
            out, stack = [], [asset]
            while stack:
                cur = stack.pop()
                for e in self._lin()["edges"]:
                    if e["to"] == cur and e["from"] not in out:
                        out.append(e["from"]); stack.append(e["from"])
            return out
        return self._call("lineage_upstream", {"asset": asset}, run)

    def downstream(self, asset):
        def run():
            out, stack = [], [asset]
            while stack:
                cur = stack.pop()
                for e in self._lin()["edges"]:
                    if e["from"] == cur and e["to"] not in out:
                        out.append(e["to"]); stack.append(e["to"])
            return out
        return self._call("lineage_downstream", {"asset": asset}, run)

    # ------------------------------------------------------------------ generic
    def run_sql(self, sql):
        try:
            return self._call("run_sql", {"sql": sql}, lambda: self.db.query(sql))
        except ReadOnlyViolation as e:
            self.audit.block("run_sql", {"sql": sql}, str(e))
            raise

    # schema for LLM tool-use
    TOOL_SPECS = [
        ("list_metrics", "List metric names recorded for an asset", {"asset": "string"}),
        ("metric_series", "Hourly time series for asset+metric (ISO since/until optional)", {"asset": "string", "metric": "string", "since": "string?", "until": "string?"}),
        ("job_runs", "Run history for a job", {"job": "string", "since": "string?"}),
        ("search_logs", "Regex search over a job's logs", {"job": "string", "pattern": "string", "since": "string?"}),
        ("config_changes", "Config change history", {"since": "string?", "until": "string?", "job": "string?"}),
        ("commits", "Git commits (optionally for one file path)", {"since": "string?", "until": "string?", "path": "string?"}),
        ("deployments", "Deployments", {"since": "string?", "service": "string?"}),
        ("schema_history", "Schema versions of an asset", {"asset": "string"}),
        ("quota_usage", "Cloud quota usage", {"since": "string?"}),
        ("planned_events", "Planned backfills / maintenance calendar", {}),
        ("node", "Lineage metadata for an asset (job, code path, tier)", {"asset": "string"}),
        ("upstream", "All upstream dependencies of an asset", {"asset": "string"}),
        ("downstream", "All downstream dependents of an asset", {"asset": "string"}),
        ("run_sql", "Read-only SQL (SELECT only) on tables metrics, job_runs, schemas, deployments, quota_usage", {"sql": "string"}),
    ]
