"""The agent's toolbox. These read-only lookups are the only way the agent (or the optional language model)
can see the platform. Every call is numbered, timed, limited, masked and written to the audit trail.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time

from .config import BUDGET
from .connectors import Connector, SourceUnavailable
from .masking import Masker
from .readonly import QueryTimeout, ReadOnlyViolation
from .timeutil import shift
from .untrusted import flatten, looks_like_instruction


class Rows(list):
    """A lookup result that remembers where it came from. `unavailable` holds the reason if the source failed."""
    call_id: str = ""
    system: str = ""
    unavailable: str | None = None


class BudgetExceeded(RuntimeError):
    pass


class Audit:
    def __init__(self):
        self.calls: list[dict] = []
        self.results: dict[str, str] = {}      # masked JSON of what each lookup returned, for citation checks
        self.samples: dict[str, list] = {}     # first rows, shown next to the evidence
        self.refused: list[dict] = []

    def totals(self) -> dict:
        by_tool: dict[str, int] = {}
        for c in self.calls:
            by_tool[c["tool"]] = by_tool.get(c["tool"], 0) + 1
        return {"tool_calls": len(self.calls), "by_tool": dict(sorted(by_tool.items(), key=lambda kv: -kv[1]))}


class Toolbox:
    """There is intentionally no method here that changes anything."""

    def __init__(self, connector: Connector, trace, as_of: str | None = None):
        self.source, self.trace, self.as_of = connector, trace, as_of
        self.audit, self.masker = Audit(), Masker()
        self.security: list[dict] = []           # instruction-like text found in platform data
        self.unavailable: dict[str, str] = {}
        self.stage = "observe"
        self._t0 = time.monotonic()
        self._cache: dict = {}

    # ------------------------------------------------------------------ plumbing
    def _until(self, until):
        return min(until, self.as_of) if until and self.as_of else until or self.as_of

    def _call(self, tool, system, args, fn, text=False):
        key = (tool, json.dumps(args, sort_keys=True, default=str))
        if key in self._cache:
            return self._cache[key]
        if len(self.audit.calls) >= BUDGET["max_tool_calls"] or time.monotonic() - self._t0 > BUDGET["max_seconds"]:
            raise BudgetExceeded("investigation budget used up")
        out, t = Rows(), time.perf_counter()
        out.call_id, out.system = f"C{len(self.audit.calls) + 1:03d}", system
        try:
            data = fn()
            data = [data] if isinstance(data, dict) else list(data)
            out.extend(self._screen(tool, out.call_id, args, self.masker.mask(data)) if text else data)
        except (SourceUnavailable, QueryTimeout, sqlite3.Error, OSError, ValueError, KeyError) as e:
            if isinstance(e, ReadOnlyViolation):
                self.audit.refused.append({"tool": tool, "args": args, "reason": str(e)})
                raise
            out.unavailable = getattr(e, "reason", None) or f"{type(e).__name__}: {e}"
            if system not in self.unavailable:
                self.unavailable[system] = out.unavailable
                self.trace.add("thought", self.stage, f"Could not read {system} ({out.unavailable}). Carrying on without it and noting it as missing evidence.")
        ms = round((time.perf_counter() - t) * 1000, 1)
        shown = {k: v for k, v in args.items() if v is not None}
        self.audit.calls.append({"id": out.call_id, "tool": tool, "system": system, "args": shown, "rows": len(out), "ms": ms,
                                 "mode": "read", **({"unavailable": out.unavailable} if out.unavailable else {})})
        self.audit.results[out.call_id] = json.dumps(out, ensure_ascii=False, default=str)
        self.audit.samples[out.call_id] = [r for r in out[:4]] if text or len(out) <= 4 else [out[0], out[1], out[-2], out[-1]]
        self.trace.add("call", self.stage, id=out.call_id, tool=tool, args=shown, rows=len(out), took_ms=ms, unavailable=out.unavailable)
        self._cache[key] = out
        return out

    def _screen(self, tool, call_id, args, rows):
        """Quarantine text that reads like an instruction to an AI. It stays visible to people, but is not evidence."""
        clean = []
        for r in rows:
            if looks_like_instruction(flatten(r)):
                excerpt = next(p for p in flatten(r).split("\n") if looks_like_instruction(p)) if any(
                    looks_like_instruction(p) for p in flatten(r).split("\n")) else flatten(r)
                where = args.get("job") or (r.get("sha") or r.get("id") or r.get("file") if isinstance(r, dict) else None) or tool
                finding = {"found_in": f"{tool}: {where}", "call": call_id, "text": excerpt[:220]}
                if finding["text"] not in {f["text"] for f in self.security}:
                    self.security.append(finding)
                    self.trace.add("security", self.stage, f"Instruction-like text found in {finding['found_in']}. Treated as data, not followed: \"{finding['text'][:140]}\"")
                if isinstance(r, dict):          # keep the facts of the record, drop only the free text
                    clean.append({k: ("[text withheld: reads like an instruction]" if isinstance(v, str) and looks_like_instruction(v) else v) for k, v in r.items()})
            else:
                clean.append(r)
        return clean

    # ------------------------------------------------------------------ lookups
    def alert(self):
        def read():
            a = self.source.alert()
            self.masker.salt = str(a.get("alert_id") or f"{a['asset']}{a['ts']}")      # tags differ from incident to incident
            return a
        return self._call("alert", "monitoring", {}, read, text=True)

    def lineage(self):
        return self._call("lineage", "lineage", {}, self.source.lineage, text=True)

    def metric_names(self, asset):
        return self._call("metric_names", "metrics", {"asset": asset}, lambda: self.source.metric_names(asset))

    def metric_series(self, asset, metric, since=None, until=None):
        until = self._until(until)
        return self._call("metric_series", "metrics", {"asset": asset, "metric": metric, "since": since, "until": until},
                          lambda: self.source.series(asset, metric, since, until))

    def next_value(self, asset, metric):
        """Has the next hourly value arrived? The value itself is not used until the agent moves its clock forward."""
        lo, hi = shift(self.as_of, seconds=1), shift(self.as_of, hours=1)
        return bool(self._call("next_value", "metrics", {"asset": asset, "metric": metric, "after": self.as_of}, lambda: self.source.series(asset, metric, lo, hi)))

    def job_runs(self, job, since=None, until=None):
        until = self._until(until)
        return self._call("job_runs", "scheduler", {"job": job, "since": since, "until": until},
                          lambda: self.source.job_runs(job, since, until), text=True)

    def search_logs(self, job, pattern, since=None, until=None):
        until, rx = self._until(until), re.compile(pattern, re.I)
        return self._call("search_logs", "logs", {"job": job, "pattern": pattern, "since": since, "until": until},
                          lambda: [ln for ln in self.source.log_lines(job, since, until) if rx.search(ln)][:BUDGET["max_log_lines"]], text=True)

    def changes(self, since=None, until=None):
        until = self._until(until)
        return self._call("changes", "change log", {"since": since, "until": until}, lambda: self.source.changes(since, until), text=True)

    def job_config(self, job):
        return self._call("job_config", "configuration", {"job": job}, lambda: self.source.job_config(job), text=True)

    def commits(self, since=None, until=None, path=None):
        until = self._until(until)
        return self._call("commits", "git", {"path": path, "since": since, "until": until},
                          lambda: [c for c in self.source.commits(since, until) if not path or path in c["files"]], text=True)

    def deployments(self, since=None, until=None, service=None):
        until = self._until(until)
        return self._call("deployments", "deployments", {"service": service, "since": since, "until": until},
                          lambda: [d for d in self.source.deployments(since, until) if not service or d["service"] == service], text=True)

    def schema_history(self, asset):
        return self._call("schema_history", "schema registry", {"asset": asset, "until": self.as_of},
                          lambda: self.source.schema_history(asset, self.as_of))

    def quota_usage(self, since=None, until=None):
        until = self._until(until)
        return self._call("quota_usage", "cloud quota", {"since": since, "until": until}, lambda: self.source.quota(since, until))

    def planned_events(self):
        return self._call("planned_events", "calendar", {}, self.source.calendar, text=True)

    def status_feed(self, since=None, until=None):
        until = self._until(until)
        return self._call("status_feed", "status pages", {"since": since, "until": until}, lambda: self.source.status_feed(since, until), text=True)

    def ticket(self, id):
        return self._call("ticket", "tickets", {"id": id}, lambda: [t for t in self.source.tickets() if t["id"] == id], text=True)

    def past_incidents(self):
        return self._call("past_incidents", "incident history", {}, self.source.incidents, text=True)

    # What the optional language model may call: name -> (description, {argument: required?})
    SPECS = {
        "metric_names": ("List the metrics recorded for an asset", {"asset": True}),
        "metric_series": ("Hourly values of one metric", {"asset": True, "metric": True, "since": False, "until": False}),
        "job_runs": ("Run history of a job", {"job": True, "since": False, "until": False}),
        "search_logs": ("Search a job's log with a regular expression", {"job": True, "pattern": True, "since": False, "until": False}),
        "changes": ("Configuration, permission, network and schedule changes", {"since": False, "until": False}),
        "commits": ("Commits, optionally for one file", {"path": False, "since": False, "until": False}),
        "deployments": ("Deployments, optionally for one job", {"service": False, "since": False, "until": False}),
        "schema_history": ("Schema versions of an asset", {"asset": True}),
        "quota_usage": ("Cloud quota usage", {"since": False, "until": False}),
        "status_feed": ("Status page entries of cloud and API providers", {"since": False, "until": False}),
        "planned_events": ("Planned backfills and maintenance", {}),
    }
