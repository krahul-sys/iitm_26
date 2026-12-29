"""Data sources. A connector answers questions about one platform; it has read methods only.

* `SnapshotConnector` reads the folder the simulator writes.
* `MappedConnector` reads your own exports (CSV, JSON, JSON lines, SQLite, text logs, a git repository).
  A `sources.json` file says where each kind of data is and what its columns are called; no code needed.
* For a live system, subclass `Connector` and run the same questions against it with a read-only account.

A source that is missing or fails raises `SourceUnavailable`. The agent carries on, lists it as missing
evidence and lowers its confidence. It never mistakes "could not look" for "nothing there".
"""
from __future__ import annotations

import csv
import glob
import json
import os
import re
import sqlite3
import subprocess

from .config import BUDGET
from .readonly import ReadOnlyDB, read_text
from .timeutil import normalise

CAPABILITIES = ["alert", "lineage", "metrics", "job_runs", "logs", "changes", "configs", "commits", "deployments",
                "schemas", "quota", "calendar", "status_feed", "tickets", "incidents"]


class SourceUnavailable(RuntimeError):
    def __init__(self, source: str, reason: str):
        super().__init__(f"{source}: {reason}")
        self.source, self.reason = source, reason


def _between(rows, field, since, until):
    return [r for r in rows if (not since or r[field] >= since) and (not until or r[field] <= until)]


class Connector:
    """Everything is built on `records(kind)`. Override single methods where the source can filter for itself."""

    name = "connector"

    def records(self, kind: str) -> list[dict]:
        raise SourceUnavailable(kind, "not provided by this connector")

    def paths(self) -> list[str]:
        """Files to fingerprint before and after the investigation."""
        return []

    def close(self) -> None:
        pass

    # -- questions the agent can ask
    def alert(self) -> dict:
        return self.records("alert")

    def lineage(self) -> dict:
        return self.records("lineage")

    def metric_names(self, asset):
        return sorted({r["metric"] for r in self.records("metrics") if r["asset"] == asset})

    def series(self, asset, metric, since=None, until=None):
        rows = [r for r in self.records("metrics") if r["asset"] == asset and r["metric"] == metric]
        return sorted((r["ts"], float(r["value"])) for r in _between(rows, "ts", since, until))

    def job_runs(self, job, since=None, until=None):
        rows = [r for r in self.records("job_runs") if r["job"] == job]
        return sorted(_between(rows, "start_ts", since, until), key=lambda r: r["start_ts"])

    def log_lines(self, job, since=None, until=None):
        rows = [r for r in self.records("logs") if r["job"] == job]
        return [r["line"] for r in sorted(_between(rows, "ts", since, until), key=lambda r: r["ts"])]

    def changes(self, since=None, until=None):
        return sorted(_between(self.records("changes"), "ts", since, until), key=lambda r: r["ts"])

    def job_config(self, job):
        return next((r for r in self.records("configs") if r.get("job") == job), {})

    def commits(self, since=None, until=None):
        return sorted(_between(self.records("commits"), "ts", since, until), key=lambda r: r["ts"])

    def deployments(self, since=None, until=None):
        return sorted(_between(self.records("deployments"), "ts", since, until), key=lambda r: r["ts"])

    def schema_history(self, asset, until=None):
        rows = [r for r in self.records("schemas") if r["asset"] == asset]
        return sorted(_between(rows, "ts", None, until), key=lambda r: r["ts"])

    def quota(self, since=None, until=None):
        return sorted(_between(self.records("quota"), "ts", since, until), key=lambda r: (r["ts"], r["resource"]))

    def calendar(self):
        return self.records("calendar")

    def status_feed(self, since=None, until=None):
        return [r for r in self.records("status_feed") if (not until or r["start"] <= until) and (not since or not r.get("end") or r["end"] >= since)]

    def tickets(self):
        return self.records("tickets")

    def incidents(self):
        return self.records("incidents")


# ------------------------------------------------------------------------------------ simulator folder
class SnapshotConnector(Connector):
    name = "snapshot"
    FILES = {"alert": "alert.json", "lineage": "lineage.json", "changes": "config_history.json", "commits": "repo_commits.json",
             "calendar": "calendar.json", "status_feed": "status_feed.json", "tickets": "tickets.json", "incidents": "past_incidents.json"}

    def __init__(self, root: str):
        self.root = root
        self.db = ReadOnlyDB(os.path.join(root, "platform.db"), BUDGET["call_timeout_s"], BUDGET["max_rows"])
        self._cache: dict = {}

    def paths(self):
        return [self.root]

    def close(self):
        self.db.close()

    def records(self, kind):
        if kind not in self._cache:
            path = os.path.join(self.root, self.FILES.get(kind, "-"))
            if not os.path.exists(path):
                raise SourceUnavailable(kind, "not found")
            self._cache[kind] = json.loads(read_text(path))
        return self._cache[kind]

    def _sql(self, sql, params, field, since, until, order):
        if since:
            sql += f" AND {field} >= ?"
            params = (*params, since)
        if until:
            sql += f" AND {field} <= ?"
            params = (*params, until)
        return self.db.query(f"{sql} ORDER BY {order}", params)

    def metric_names(self, asset):
        return [r["metric"] for r in self.db.query("SELECT DISTINCT metric FROM metrics WHERE asset = ? ORDER BY metric", (asset,))]

    def series(self, asset, metric, since=None, until=None):
        return [(r["ts"], r["value"]) for r in self._sql(
            "SELECT ts, value FROM metrics WHERE asset = ? AND metric = ?", (asset, metric), "ts", since, until, "ts")]

    def job_runs(self, job, since=None, until=None):
        return self._sql("SELECT run_id, job, asset, start_ts, end_ts, status, error FROM job_runs WHERE job = ?", (job,),
                         "start_ts", since, until, "start_ts")

    def log_lines(self, job, since=None, until=None):
        path = os.path.join(self.root, "logs", f"{job}.log")
        if not os.path.exists(path):
            return []
        return [ln for ln in read_text(path).splitlines()
                if (not since or ln[:20] >= since) and (not until or ln[:20] <= until)]

    def job_config(self, job):
        path = os.path.join(self.root, "configs", f"{job}.json")
        return json.loads(read_text(path)) if os.path.exists(path) else {}

    def deployments(self, since=None, until=None):
        return self._sql("SELECT ts, service, version, author, description FROM deployments WHERE 1 = 1", (), "ts", since, until, "ts")

    def schema_history(self, asset, until=None):
        rows = self._sql("SELECT asset, version, ts, columns FROM schemas WHERE asset = ?", (asset,), "ts", None, until, "ts")
        return [{**r, "columns": json.loads(r["columns"])} for r in rows]

    def quota(self, since=None, until=None):
        return self._sql("SELECT ts, resource, used, quota_limit FROM quota_usage WHERE 1 = 1", (), "ts", since, until, "ts, resource")


# ------------------------------------------------------------------------------------ your own data
_DEFAULTS = {"metrics": ["ts", "asset", "metric", "value"], "job_runs": ["start_ts", "job", "status"], "changes": ["ts", "file", "key"],
             "commits": ["ts", "sha", "files"], "deployments": ["ts", "service"], "schemas": ["asset", "ts", "columns"],
             "quota": ["ts", "resource", "used", "quota_limit"], "logs": ["ts", "job", "line"], "alert": ["asset", "metric", "ts"]}
_TIMES = ("ts", "start_ts", "end_ts", "start", "end")


class MappedConnector(Connector):
    """Reads whatever `sources.json` describes. Example entry:

        "metrics": {"format": "csv", "path": "exports/metrics.csv",
                    "columns": {"ts": "time", "asset": "table_name", "metric": "check", "value": "result"},
                    "values":  {"metric": {"rows_loaded": "row_count", "lag_minutes": "freshness_min"}}}

    `columns` maps our field to your column. `values` renames values inside a field.
    """
    name = "mapped"

    def __init__(self, root: str, spec: dict | None = None):
        self.root = root
        self.spec = spec or json.loads(read_text(os.path.join(root, "sources.json")))
        unknown = set(self.spec) - set(CAPABILITIES) - {"about"}
        if unknown:
            raise ValueError(f"sources.json: unknown source(s) {sorted(unknown)}; expected {CAPABILITIES}")
        self._cache: dict = {}

    def paths(self):
        return [self.root]

    def records(self, kind):
        if kind not in self._cache:
            spec = self.spec.get(kind)
            if not spec:
                raise SourceUnavailable(kind, "not listed in sources.json")
            rows = self._load(kind, spec)
            if kind == "lineage":
                self._cache[kind] = rows
            elif kind == "alert":
                self._cache[kind] = self._map(kind, spec, rows if isinstance(rows, dict) else rows[0])
            else:
                self._cache[kind] = [self._map(kind, spec, r) for r in rows]
        return self._cache[kind]

    def _load(self, kind, spec):
        fmt, path = spec.get("format", "json"), os.path.join(self.root, spec.get("path", ""))
        if fmt == "git":
            return self._git(path, spec)
        if fmt == "text":
            return self._text_logs(path, spec)
        files = sorted(glob.glob(path))
        if not files:
            raise SourceUnavailable(kind, f"no file matches {spec.get('path')}")
        if fmt == "sqlite":
            db = ReadOnlyDB(files[0], BUDGET["call_timeout_s"], 1_000_000)
            try:
                return db.query(spec.get("query") or f"SELECT * FROM {spec['table']}")
            except sqlite3.Error as e:
                raise SourceUnavailable(kind, str(e)) from None
            finally:
                db.close()
        rows: list = []
        for f in files:
            text = read_text(f)
            if fmt == "csv":
                rows += list(csv.DictReader(text.splitlines()))
            elif fmt == "jsonl":
                rows += [json.loads(ln) for ln in text.splitlines() if ln.strip()]
            elif fmt == "json":
                data = json.loads(text)
                if isinstance(data, dict) and kind not in ("alert", "lineage"):
                    data = [data]
                if len(files) == 1:
                    return data
                rows += data
            else:
                raise ValueError(f"sources.json: {kind} has unknown format {fmt!r}")
        return rows

    def _map(self, kind, spec, row):
        columns, values = spec.get("columns", {}), spec.get("values", {})
        out = {**row, **{ours: row[theirs] for ours, theirs in columns.items() if theirs in row}, **spec.get("constants", {})}
        for field, table in values.items():
            if field in out:
                out[field] = table.get(str(out[field]), out[field])
        missing = [f for f in _DEFAULTS.get(kind, []) if f not in out]
        if missing:
            raise SourceUnavailable(kind, f"field(s) {missing} not found; map them under \"columns\" in sources.json")
        for f in _TIMES:
            if out.get(f):
                out[f] = normalise(out[f])
        for f in ("files", "columns"):
            if isinstance(out.get(f), str):
                out[f] = json.loads(out[f]) if out[f].lstrip().startswith(("[", "{")) else re.split(r"[;,]\s*", out[f])
        return out

    def _text_logs(self, path, spec):
        """`path` contains {job}, e.g. logs/{job}.log. `time` is a regular expression whose first group is the time."""
        rx = re.compile(spec.get("time", r"^\W?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?)"))
        before, _, after = path.replace("\\", "/").partition("{job}")
        rows = []
        for f in sorted(glob.glob(before + "*" + after)):
            job, ts = f.replace("\\", "/")[len(before):len(f) - len(after) if after else None], ""
            for line in read_text(f).splitlines():
                m = rx.search(line)
                ts = normalise(m.group(1)) if m else ts        # a stack trace line keeps the time of the line above it
                if ts:
                    rows.append({"job": job, "ts": ts, "line": line if line.startswith(ts) else f"{ts} {line}"})
        if not rows:
            raise SourceUnavailable("logs", f"no readable log lines at {spec.get('path')}")
        return rows

    @staticmethod
    def _git(path, spec):
        """A real git repository, read with `git log` only."""
        cmd = ["git", "--no-optional-locks", "-C", path, "log", f"--max-count={spec.get('max', 400)}", "--date=unix", "--no-color",
               "--no-ext-diff", "-p", "--unified=2", "--format=%x1e%h%x1f%ad%x1f%an%x1f%B%x1f"]
        try:
            text = subprocess.run(cmd, capture_output=True, timeout=30, check=True).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError) as e:
            raise SourceUnavailable("commits", f"git log failed ({type(e).__name__})") from None
        rows = []
        for block in text.split("\x1e")[1:]:
            sha, ts, author, message, diff = block.split("\x1f", 4)
            rows.append({"sha": sha, "ts": ts, "author": author, "message": message.strip(),
                         "files": re.findall(r"^\+\+\+ b/(.+)$|^--- a/(.+)$", diff, re.M), "diff": diff.strip()})
            rows[-1]["files"] = sorted({a or b for a, b in rows[-1]["files"]})
        return rows


class OutageConnector(Connector):
    """Wraps another connector and makes some of its sources fail. Used to test and demonstrate that behaviour."""

    _METHODS = {"metrics": ["metric_names", "series"], "job_runs": ["job_runs"], "logs": ["log_lines"], "changes": ["changes"],
                "configs": ["job_config"], "commits": ["commits"], "deployments": ["deployments"], "schemas": ["schema_history"],
                "quota": ["quota"], "calendar": ["calendar"], "status_feed": ["status_feed"], "tickets": ["tickets"], "incidents": ["incidents"]}

    def __init__(self, inner: Connector, down):
        self.inner, self.down = inner, sorted(down)
        self.name = f"{inner.name} (down: {', '.join(self.down)})"
        self._blocked = {m: kind for kind in self.down for m in self._METHODS[kind]}

    def __getattribute__(self, item):
        if item in ("inner", "down", "name", "_blocked", "_METHODS", "__class__", "__dict__"):
            return object.__getattribute__(self, item)
        blocked = object.__getattribute__(self, "_blocked")
        if item in blocked:
            def fail(*a, **k):
                raise SourceUnavailable(blocked[item], "connection refused")
            return fail
        return getattr(object.__getattribute__(self, "inner"), item)


def connect(root: str) -> Connector:
    """Pick the connector for a folder: `sources.json` means mapped data, `platform.db` means a simulator snapshot."""
    if os.path.exists(os.path.join(root, "sources.json")):
        return MappedConnector(root)
    if os.path.exists(os.path.join(root, "platform.db")):
        return SnapshotConnector(root)
    raise FileNotFoundError(f"{root} has neither platform.db nor sources.json. See docs/BRING_YOUR_OWN_DATA.md")


def readiness(source: Connector) -> list[tuple[str, bool, str]]:
    """Which kinds of data can be read here? Returns (name, usable, what was found or what is wrong)."""
    alert, lineage = source.alert(), source.lineage()
    asset, metric, ids = alert["asset"], alert["metric"], [n["id"] for n in lineage["nodes"]]
    jobs = {n["id"]: n["job"] for n in lineage["nodes"] if n.get("job")}
    job = jobs.get(asset) or next(iter(jobs.values()), None)
    out = [("alert", True, f"{alert.get('alert_id', 'no id')} on {asset}.{metric} at {alert['ts']}"),
           ("lineage", asset in ids, f"{len(ids)} assets, {len(lineage['edges'])} links, {len(jobs)} jobs" + ("" if asset in ids else f"; the alerted asset {asset} is not among them"))]
    look = {"metrics": lambda: (source.series(asset, metric), f"values of {asset}.{metric}"), "job_runs": lambda: (source.job_runs(job), f"runs of {job}"),
            "logs": lambda: (source.log_lines(job), f"log lines of {job}"), "changes": lambda: (source.changes(), "changes"), "configs": lambda: (source.job_config(job), f"settings of {job}"),
            "commits": lambda: (source.commits(), "commits"), "deployments": lambda: (source.deployments(), "deployments"), "schemas": lambda: (source.schema_history(asset), f"schema versions of {asset}"),
            "quota": lambda: (source.quota(), "quota readings"), "calendar": lambda: (source.calendar(), "planned events"), "status_feed": lambda: (source.status_feed(), "status page entries"),
            "tickets": lambda: (source.tickets(), "tickets"), "incidents": lambda: (source.incidents(), "past incidents")}
    for name, fn in look.items():
        try:
            rows, what = fn()
            enough = name != "metrics" or len(rows) >= 48
            out.append((name, enough, f"{len(rows)} {what}" + ("" if enough else "; at least 48 hourly values are needed, 28 days are better")))
        except (SourceUnavailable, sqlite3.Error, KeyError, ValueError, OSError, TypeError) as e:
            out.append((name, False, getattr(e, "reason", None) or f"{type(e).__name__}: {e}"))
    return out
