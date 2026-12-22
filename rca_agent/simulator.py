"""
Live data platform simulator.

Generates a realistic, self-contained data platform snapshot (metrics, job runs,
logs, configs, repo history, schemas, lineage, quotas, calendar, past incidents)
and injects ONE randomised fault (or a false alarm) somewhere in the graph.

The fault class, the node it hits, the time, the magnitude and the red herrings are
all randomised from a seed, so the agent can never be tuned to a fixed incident.
Ground truth is returned to the caller and written OUTSIDE the platform directory,
so the agent has no way to read it.
"""
from __future__ import annotations

import json
import math
import os
import random
import sqlite3
from datetime import datetime, timedelta, timezone

FMT = "%Y-%m-%dT%H:%M:%SZ"
HOURS = 24 * 7


def ts(dt: datetime) -> str:
    return dt.strftime(FMT)


# ----------------------------------------------------------------------------- platform
NODES = {
    "src.orders_api":   {"type": "source", "system": "REST API (orders)", "tier": 3, "job": None},
    "src.payments_api": {"type": "source", "system": "REST API (payments)", "tier": 3, "job": None},
    "src.events_stream": {"type": "source", "system": "Pub/Sub topic shipment-events", "tier": 3, "job": None},
    "raw.orders":   {"type": "table", "system": "BigQuery", "tier": 2, "job": "ingest_orders", "code": "ingestion/orders_ingest.py", "source": "src.orders_api"},
    "raw.payments": {"type": "table", "system": "BigQuery", "tier": 2, "job": "ingest_payments", "code": "ingestion/payments_ingest.py", "source": "src.payments_api"},
    "raw.events":   {"type": "table", "system": "BigQuery", "tier": 2, "job": "ingest_events", "code": "ingestion/events_ingest.py", "source": "src.events_stream"},
    "stg.orders":   {"type": "table", "system": "BigQuery", "tier": 2, "job": "transform_stg_orders", "code": "transforms/stg_orders.sql"},
    "stg.payments": {"type": "table", "system": "BigQuery", "tier": 2, "job": "transform_stg_payments", "code": "transforms/stg_payments.py"},
    "mart.fct_revenue":   {"type": "table", "system": "BigQuery", "tier": 1, "job": "build_fct_revenue", "code": "transforms/fct_revenue.sql"},
    "mart.fct_shipments": {"type": "table", "system": "BigQuery", "tier": 2, "job": "build_fct_shipments", "code": "transforms/fct_shipments.py"},
    "dash.exec_revenue":  {"type": "dashboard", "system": "Looker", "tier": 1, "job": None},
    "dash.ops_shipments": {"type": "dashboard", "system": "Looker", "tier": 2, "job": None},
}
EDGES = [
    ("src.orders_api", "raw.orders"), ("src.payments_api", "raw.payments"), ("src.events_stream", "raw.events"),
    ("raw.orders", "stg.orders"), ("raw.payments", "stg.payments"),
    ("stg.orders", "mart.fct_revenue"), ("stg.payments", "mart.fct_revenue"),
    ("stg.orders", "mart.fct_shipments"), ("raw.events", "mart.fct_shipments"),
    ("mart.fct_revenue", "dash.exec_revenue"), ("mart.fct_shipments", "dash.ops_shipments"),
]
KEY_COLS = {
    "raw.orders": ["order_id", "customer_id", "amount"], "raw.payments": ["payment_id", "order_id", "amount"],
    "raw.events": ["event_id", "order_id", "status"], "stg.orders": ["order_id", "customer_id", "amount"],
    "stg.payments": ["payment_id", "order_id", "amount"], "mart.fct_revenue": ["order_id", "revenue"],
    "mart.fct_shipments": ["order_id", "ship_status"],
}
BASE_ROWS = {"raw.orders": 12000, "raw.payments": 11000, "raw.events": 30000, "stg.orders": 11800,
             "stg.payments": 10900, "mart.fct_revenue": 10500, "mart.fct_shipments": 11500}
SOURCES_API = ["src.orders_api", "src.payments_api"]
AUTHORS = ["priya.n", "arjun.k", "mei.l", "sam.o", "dana.r", "vikram.s"]

SCENARIOS = ["schema_change", "job_resource_config", "auth_failure", "api_rate_limit", "code_defect",
             "sql_defect", "cloud_quota", "upstream_data_quality", "false_alarm_planned", "false_alarm_transient", "novel_unknown"]


def children(n):
    return [b for a, b in EDGES if a == n]


def parents(n):
    return [a for a, b in EDGES if b == n]


def descendants(n):
    out, stack = [], [n]
    while stack:
        for c in children(stack.pop()):
            if c not in out:
                out.append(c)
                stack.append(c)
    return out


# ----------------------------------------------------------------------------- generator
class Platform:
    def __init__(self, seed: int, now: datetime):
        self.r = random.Random(seed)
        self.now = now.replace(minute=0, second=0, microsecond=0)
        self.t0 = self.now - timedelta(hours=HOURS - 1)
        self.hours = [self.t0 + timedelta(hours=i) for i in range(HOURS)]
        self.metrics = {}      # (asset, metric) -> list[float]
        self.job_runs, self.logs, self.config_changes = [], [], []
        self.commits, self.deployments, self.schemas = [], [], []
        self.quota, self.calendar = [], []
        self.configs = {}
        self._baseline()

    # ---- normal behaviour
    def _season(self, h):
        return 1 + 0.35 * math.sin(2 * math.pi * (h.hour - 8) / 24) + (0.08 if h.weekday() < 5 else -0.1)

    def _baseline(self):
        r = self.r
        for n, meta in NODES.items():
            if meta["type"] == "table":
                b = BASE_ROWS[n]
                self.metrics[(n, "row_count")] = [max(0.0, b * self._season(h) * r.gauss(1, 0.03)) for h in self.hours]
                self.metrics[(n, "freshness_min")] = [r.uniform(25, 70) for _ in self.hours]
                self.metrics[(n, "duplicate_rate")] = [abs(r.gauss(0.001, 0.0005)) for _ in self.hours]
                self.metrics[(n, "job_duration_s")] = [r.gauss(300, 25) for _ in self.hours]
                self.metrics[(n, "error_count")] = [float(r.random() < 0.02) for _ in self.hours]
                for c in KEY_COLS[n]:
                    self.metrics[(n, f"null_rate.{c}")] = [abs(r.gauss(0.002, 0.001)) for _ in self.hours]
                self.configs[meta["job"]] = {"job": meta["job"], "executor_memory_gb": 8, "max_concurrency": 4,
                                             "retries": 3, "page_size": 500, "credential_ref": f"sm://{meta['job']}-sa/v3",
                                             "schedule": "0 * * * *", "target": n}
                self.schemas.append({"asset": n, "version": 1, "ts": ts(self.t0 - timedelta(days=20)),
                                     "columns": KEY_COLS[n] + ["created_at", "updated_at"]})
            elif meta["type"] == "source" and n in SOURCES_API:
                self.metrics[(n, "api_latency_ms")] = [r.gauss(180, 20) for _ in self.hours]
                self.metrics[(n, "api_error_rate")] = [abs(r.gauss(0.003, 0.002)) for _ in self.hours]
            elif meta["type"] == "dashboard":
                self.metrics[(n, "query_error_rate")] = [abs(r.gauss(0.002, 0.001)) for _ in self.hours]
        for n in ["raw.orders", "raw.payments", "raw.events"]:
            self.schemas.append({"asset": NODES[n]["source"], "version": 1, "ts": ts(self.t0 - timedelta(days=30)),
                                 "columns": KEY_COLS[n] + ["created_at", "updated_at"]})
        # quotas normal
        for i, h in enumerate(self.hours):
            self.quota.append({"ts": ts(h), "resource": "bigquery.slots", "used": r.uniform(300, 650), "limit": 2000})
            self.quota.append({"ts": ts(h), "resource": "bigquery.load_jobs", "used": r.uniform(100, 400), "limit": 1500})
        # job runs + normal logs
        for n, meta in NODES.items():
            if not meta.get("job"):
                continue
            for i, h in enumerate(self.hours):
                self.job_runs.append({"run_id": f"{meta['job']}-{i:04d}", "job": meta["job"], "asset": n,
                                      "start_ts": ts(h + timedelta(minutes=5)), "end_ts": ts(h + timedelta(minutes=10)),
                                      "status": "SUCCESS", "rows_written": None, "error": None, "_i": i})
                if i % 6 == 0:
                    self._log(h + timedelta(minutes=6), "INFO", meta["job"], f"run started target={n}")
                    self._log(h + timedelta(minutes=10), "INFO", meta["job"], f"run finished OK target={n}")
        # dashboards / sources get no jobs; past incident one week ago, recovered (red herring history)
        self._red_herrings()

    def _log(self, t, level, job, msg):
        self.logs.append({"ts": ts(t), "level": level, "job": job, "message": msg})

    def _red_herrings(self):
        r = self.r
        files = ["README.md", "docs/runbook.md", "transforms/dim_customers.sql", "ingestion/common/http.py",
                 "dashboards/ops.lkml", "tests/test_utils.py"]
        for _ in range(r.randint(3, 6)):
            t = self.now - timedelta(hours=r.uniform(2, 150))
            f = r.choice(files)
            self.commits.append({"sha": "%07x" % r.getrandbits(28), "ts": ts(t), "author": r.choice(AUTHORS),
                                 "message": r.choice(["docs: update runbook", "chore: bump deps", "refactor: tidy helpers",
                                                      "feat: add customer tier", "test: more coverage"]),
                                 "files": [f], "diff": f"--- a/{f}\n+++ b/{f}\n@@ minor non-functional change @@"})
        for _ in range(r.randint(1, 3)):
            job = r.choice([m["job"] for m in NODES.values() if m.get("job")])
            t = self.now - timedelta(hours=r.uniform(30, 160))
            self.config_changes.append({"ts": ts(t), "file": f"configs/{job}.json", "key": "retries", "old": 3, "new": 3 + r.randint(1, 2),
                                        "author": r.choice(AUTHORS), "ticket": f"DATA-{r.randint(1000, 9999)}"})
            self.configs[job]["retries"] = self.config_changes[-1]["new"]
        for _ in range(r.randint(4, 9)):
            job = r.choice([m["job"] for m in NODES.values() if m.get("job")])
            t = self.now - timedelta(hours=r.uniform(1, 160))
            self._log(t, "WARN", job, r.choice(["connection reset by peer, retry 1/3 succeeded",
                                                "slow query detected (45s)", "GC pause 1.2s",
                                                "deprecated config key 'legacy_mode' ignored"]))
        # one old recovered failure
        j = self.r.choice([x for x in self.job_runs if x["_i"] < 60])
        j["status"], j["error"] = "FAILED", "transient: worker preempted"
        self._log(datetime.strptime(j["start_ts"], FMT).replace(tzinfo=timezone.utc), "ERROR", j["job"], "worker preempted; rescheduled")
        for k in range(r.randint(0, 2)):
            st = self.now + timedelta(days=r.randint(2, 9))
            self.calendar.append({"start": ts(st), "end": ts(st + timedelta(hours=4)), "type": "maintenance",
                                  "assets": [r.choice(list(BASE_ROWS))], "description": "warehouse maintenance window"})

    # ---- helpers for faults
    def idx(self, t: datetime) -> int:
        return max(0, min(HOURS - 1, int((t - self.t0).total_seconds() // 3600)))

    def apply(self, asset, metric, i0, fn, i1=None):
        s = self.metrics.get((asset, metric))
        if s is None:
            return
        for i in range(i0, i1 if i1 is not None else HOURS):
            s[i] = fn(s[i], i - i0)

    def volume(self, nodes, i0, mult, i1=None):
        for n in nodes:
            if (n, "row_count") in self.metrics:
                self.apply(n, "row_count", i0, lambda v, k: v * mult * self.r.gauss(1, 0.02), i1)

    def stale(self, nodes, i0):
        for n in nodes:
            self.apply(n, "freshness_min", i0, lambda v, k: 60 * (k + 1) + self.r.uniform(0, 20))
            self.apply(n, "row_count", i0, lambda v, k: 0.0)

    def fail_runs(self, job, i0, err, status="FAILED"):
        for j in self.job_runs:
            if j["job"] == job and j["_i"] >= i0:
                j["status"], j["error"] = status, err

    def first_cross(self, asset, metric, i0, pred):
        s = self.metrics.get((asset, metric), [])
        for i in range(i0, HOURS):
            if pred(s[i], i):
                return i
        return i0 + 1

    # ---- fault injection
    def inject(self, scenario: str) -> dict:
        r = self.r
        fi = HOURS - r.randint(6, 30)          # fault index
        ft = self.hours[fi]
        author = r.choice(AUTHORS)
        tables = [n for n, m in NODES.items() if m["type"] == "table"]
        truth = {"scenario": scenario, "fault_ts": ts(ft)}

        if scenario == "schema_change":
            raw = r.choice(["raw.orders", "raw.payments"])
            consumer = children(raw)[0]
            col = r.choice([c for c in KEY_COLS[raw] if c != KEY_COLS[raw][0] and c in KEY_COLS[consumer]])
            newcol = {"customer_id": "cust_id", "order_id": "order_ref", "amount": "amount_cents"}[col]
            src = NODES[raw]["source"]
            cols = [newcol if c == col else c for c in KEY_COLS[raw]] + ["created_at", "updated_at"]
            self.schemas.append({"asset": raw, "version": 2, "ts": ts(ft), "columns": cols})
            self.schemas.append({"asset": src, "version": 2, "ts": ts(ft - timedelta(minutes=20)), "columns": cols})
            self.apply(consumer, f"null_rate.{col}", fi, lambda v, k: r.uniform(0.96, 1.0))
            self.volume(descendants(consumer), fi + 1, r.uniform(0.02, 0.1))
            for i in range(fi, HOURS):
                self._log(self.hours[i] + timedelta(minutes=7), "WARN", NODES[consumer]["job"],
                          f"column '{col}' not found in {raw}; defaulting to NULL (schema v2 detected)")
            truth.update(root_node=raw, failure_class="schema", trigger=f"schema v2 on {raw}: {col}->{newcol}")
        elif scenario == "job_resource_config":
            node = r.choice(tables)
            job = NODES[node]["job"]
            ct = ft - timedelta(minutes=r.randint(10, 50))
            old = self.configs[job]["executor_memory_gb"]
            new = r.choice([1, 2])
            self.config_changes.append({"ts": ts(ct), "file": f"configs/{job}.json", "key": "executor_memory_gb",
                                        "old": old, "new": new, "author": author, "ticket": f"COST-{r.randint(100, 999)}"})
            self.configs[job]["executor_memory_gb"] = new
            self.fail_runs(job, fi, "Container killed by YARN: exceeded memory limits (java.lang.OutOfMemoryError: Java heap space)")
            for i in range(fi, HOURS):
                self._log(self.hours[i] + timedelta(minutes=8), "ERROR", job, "java.lang.OutOfMemoryError: Java heap space")
                self._log(self.hours[i] + timedelta(minutes=8), "ERROR", job, f"executor lost; memory limit {new}g exceeded")
            self.apply(node, "error_count", fi, lambda v, k: r.uniform(3, 6))
            self.stale([node] + descendants(node), fi)
            truth.update(root_node=node, failure_class="pipeline", trigger=f"{job} executor_memory_gb {old}->{new}")
        elif scenario == "auth_failure":
            node = r.choice(["raw.orders", "raw.payments", "raw.events"])
            job = NODES[node]["job"]
            ct = ft - timedelta(minutes=r.randint(5, 40))
            old = self.configs[job]["credential_ref"]
            new = old.replace("/v3", "/v4")
            self.config_changes.append({"ts": ts(ct), "file": f"configs/{job}.json", "key": "credential_ref",
                                        "old": old, "new": new, "author": author, "ticket": f"SEC-{r.randint(100, 999)}"})
            self.configs[job]["credential_ref"] = new
            self.fail_runs(job, fi, "401 Unauthorized: invalid_grant (service account key not recognised)")
            for i in range(fi, HOURS):
                self._log(self.hours[i] + timedelta(minutes=6), "ERROR", job, "HTTP 401 Unauthorized: invalid_grant")
            self.apply(node, "error_count", fi, lambda v, k: r.uniform(2, 4))
            self.stale([node] + descendants(node), fi)
            truth.update(root_node=node, failure_class="auth", trigger=f"credential rotated {old}->{new}")
        elif scenario == "api_rate_limit":
            src = r.choice(SOURCES_API)
            node = children(src)[0]
            job = NODES[node]["job"]
            ct = ft - timedelta(minutes=r.randint(10, 50))
            new = r.choice([24, 32, 64])
            self.config_changes.append({"ts": ts(ct), "file": f"configs/{job}.json", "key": "max_concurrency",
                                        "old": 4, "new": new, "author": author, "ticket": f"PERF-{r.randint(100, 999)}"})
            self.configs[job]["max_concurrency"] = new
            m = r.uniform(0.25, 0.5)
            self.volume([node] + descendants(node), fi, m)
            self.apply(src, "api_error_rate", fi, lambda v, k: r.uniform(0.35, 0.6))
            self.apply(src, "api_latency_ms", fi, lambda v, k: v * r.uniform(2.5, 4))
            self.fail_runs(job, fi, "partial load: 429 Too Many Requests after retries", status="PARTIAL")
            for i in range(fi, HOURS):
                for _ in range(3):
                    self._log(self.hours[i] + timedelta(minutes=r.randint(5, 9)), "WARN", job, "HTTP 429 Too Many Requests; backing off")
            truth.update(root_node=node, failure_class="api", trigger=f"{job} max_concurrency 4->{new}")
        elif scenario in ("code_defect", "sql_defect"):
            cands = [n for n in tables if NODES[n]["code"].endswith(".py" if scenario == "code_defect" else ".sql")
                     and n.startswith(("stg", "mart"))]
            node = r.choice(cands)
            job, code = NODES[node]["job"], NODES[node]["code"]
            ct = ft - timedelta(minutes=r.randint(15, 55))
            sha = "%07x" % r.getrandbits(28)
            if scenario == "code_defect":
                diff = (f"--- a/{code}\n+++ b/{code}\n-    df = orders.merge(items, on=['order_id','line_id'], how='left')\n"
                        f"+    df = orders.merge(items, on=['order_id'], how='left')")
                msg = "perf: simplify join keys"
                mult = r.uniform(1.8, 3.0)
                for n in [node] + descendants(node):
                    self.apply(n, "duplicate_rate", fi, lambda v, k: r.uniform(0.35, 0.6))
            else:
                diff = (f"--- a/{code}\n+++ b/{code}\n-WHERE status IN ('complete','shipped')\n"
                        f"+WHERE status = 'COMPLETE'")
                msg = "fix: normalise status filter"
                mult = r.uniform(0.02, 0.08)
            self.commits.append({"sha": sha, "ts": ts(ct), "author": author, "message": msg, "files": [code], "diff": diff})
            self.deployments.append({"ts": ts(ct + timedelta(minutes=8)), "service": job, "version": f"git-{sha}",
                                     "author": author, "description": f"deploy {job} @ {sha}"})
            self.volume([node] + descendants(node), fi, mult)
            truth.update(root_node=node, failure_class="code" if scenario == "code_defect" else "sql", trigger=f"commit {sha} on {code}")
        elif scenario == "cloud_quota":
            node = r.choice([n for n in tables if n.startswith(("stg", "mart"))])
            job = NODES[node]["job"]
            res = "bigquery.slots"
            for q in self.quota:
                if q["resource"] == res and q["ts"] >= ts(ft):
                    q["used"] = q["limit"] * r.uniform(1.0, 1.02)
            self.fail_runs(job, fi, "403 Quota exceeded: Your project exceeded quota for bigquery.slots")
            for i in range(fi, HOURS):
                self._log(self.hours[i] + timedelta(minutes=9), "ERROR", job, "403 Quota exceeded: project exceeded quota for bigquery.slots (reservation 'prod-etl')")
            self.apply(node, "job_duration_s", fi, lambda v, k: v * 4)
            self.apply(node, "error_count", fi, lambda v, k: r.uniform(1, 3))
            self.stale([node] + descendants(node), fi)
            truth.update(root_node=node, failure_class="gcp", trigger=f"bigquery.slots quota exhausted")
        elif scenario == "upstream_data_quality":
            node = r.choice(["raw.orders", "raw.payments"])
            col = r.choice(KEY_COLS[node][1:])
            self.apply(node, f"null_rate.{col}", fi, lambda v, k: r.uniform(0.4, 0.8))
            for c in children(node):
                if f"null_rate.{col}" in [k[1] for k in self.metrics if k[0] == c]:
                    self.apply(c, f"null_rate.{col}", fi, lambda v, k: r.uniform(0.4, 0.8))
            self.volume([d for d in descendants(node) if d.startswith("mart")], fi + 1, r.uniform(0.3, 0.6))
            for i in range(fi, HOURS):
                self._log(self.hours[i] + timedelta(minutes=10), "WARN", NODES[node]["job"], f"dq_check not_null({col}) FAILED on {node}")
            truth.update(root_node=node, failure_class="data_quality", trigger=f"source sending NULL {col}")
        elif scenario == "novel_unknown":
            # a failure class with NO playbook (e.g. clock skew writing rows to the wrong partition):
            # silent volume loss, no errors, no changes. The agent must say it does not know.
            node = r.choice([n for n in tables if n.startswith(("stg", "mart"))])
            self.volume([node] + descendants(node), fi, r.uniform(0.25, 0.4))
            truth.update(root_node=node, failure_class="unknown", trigger="clock skew (no playbook)")
        elif scenario == "false_alarm_planned":
            node = r.choice(["mart.fct_revenue", "mart.fct_shipments"])
            start = ft
            self.calendar.append({"start": ts(start - timedelta(hours=1)), "end": ts(self.now + timedelta(hours=6)),
                                  "type": "backfill", "assets": [node],
                                  "description": f"planned backfill of {node} for last 90 days (ticket DATA-{r.randint(1000, 9999)})"})
            self.volume([node], fi, r.uniform(2.5, 4.0))
            truth.update(root_node=None, failure_class="false_alarm", trigger="planned backfill")
        elif scenario == "false_alarm_transient":
            node = r.choice(["mart.fct_revenue", "mart.fct_shipments", "stg.orders"])
            fi = HOURS - r.randint(8, 14)
            ft = self.hours[fi]
            self.volume([node], fi, r.uniform(0.3, 0.5), i1=fi + 1)
            truth.update(root_node=None, failure_class="false_alarm", trigger="transient one-hour dip", fault_ts=ts(ft))
            self.alert = {"alert_id": f"ALRT-{r.randint(10000, 99999)}", "ts": ts(ft + timedelta(minutes=15)), "asset": node,
                          "metric": "row_count", "condition": "row_count < 60% of 7-day same-hour median",
                          "value": round(self.metrics[(node, 'row_count')][fi], 1), "source": "monitoring/volume-monitor"}
            truth["alert_asset"] = node
            return truth
        else:
            raise ValueError(scenario)

        # pick the alerting asset: most downstream/high-tier table that actually shows the effect
        self.alert = self._make_alert(fi, truth)
        truth["alert_asset"] = self.alert["asset"]
        return truth

    def _make_alert(self, fi, truth):
        r = self.r
        cands = []
        for n in BASE_ROWS:
            for met in [k[1] for k in self.metrics if k[0] == n]:
                s = self.metrics[(n, met)]
                pre = sorted(s[fi - 48:fi - 2])
                med = pre[len(pre) // 2] or 1e-9
                post = s[min(HOURS - 1, fi + 2)]
                ratio = post / med if med else 0
                if met == "freshness_min" and post > 180:
                    cands.append((NODES[n]["tier"], -len(descendants(n)), n, met, f"freshness_min > 180 (SLA 3h)"))
                elif met == "row_count" and (ratio < 0.6 or ratio > 1.6):
                    cands.append((NODES[n]["tier"], -len(descendants(n)), n, met, "row_count outside 0.6x-1.6x of same-hour median"))
                elif met.startswith(("null_rate", "duplicate_rate")) and post > 0.05:
                    cands.append((NODES[n]["tier"], -len(descendants(n)), n, met, f"{met} > 5%"))
        # prefer tier-1/most-downstream assets: the alert is usually far from the cause
        if not cands:
            n = truth.get("root_node") or "mart.fct_revenue"
            cands = [(NODES[n]["tier"], 0, n, "row_count", "row_count outside 0.6x-1.6x of same-hour median")]
        cands.sort(key=lambda c: (c[0], c[1], 0 if c[3] == "row_count" else 1))
        tier, _, n, met, cond = cands[0]
        ai = min(HOURS - 1, fi + r.randint(1, 3))
        return {"alert_id": f"ALRT-{r.randint(10000, 99999)}", "ts": ts(self.hours[ai] + timedelta(minutes=12)), "asset": n,
                "metric": met, "condition": cond, "value": round(self.metrics[(n, met)][ai], 4),
                "source": "monitoring/sla-monitor"}

    # ---- persistence
    def write(self, out: str):
        os.makedirs(out, exist_ok=True)
        os.makedirs(os.path.join(out, "logs"), exist_ok=True)
        os.makedirs(os.path.join(out, "configs"), exist_ok=True)
        dbp = os.path.join(out, "platform.db")
        if os.path.exists(dbp):
            os.remove(dbp)
        con = sqlite3.connect(dbp)
        c = con.cursor()
        c.execute("CREATE TABLE metrics(ts TEXT, asset TEXT, metric TEXT, value REAL)")
        c.execute("CREATE TABLE job_runs(run_id TEXT, job TEXT, asset TEXT, start_ts TEXT, end_ts TEXT, status TEXT, error TEXT)")
        c.execute("CREATE TABLE schemas(asset TEXT, version INT, ts TEXT, columns TEXT)")
        c.execute("CREATE TABLE deployments(ts TEXT, service TEXT, version TEXT, author TEXT, description TEXT)")
        c.execute("CREATE TABLE quota_usage(ts TEXT, resource TEXT, used REAL, quota_limit REAL)")
        for (a, m), s in self.metrics.items():
            c.executemany("INSERT INTO metrics VALUES (?,?,?,?)", [(ts(h), a, m, round(v, 5)) for h, v in zip(self.hours, s)])
        c.executemany("INSERT INTO job_runs VALUES (?,?,?,?,?,?,?)",
                      [(j["run_id"], j["job"], j["asset"], j["start_ts"], j["end_ts"], j["status"], j["error"]) for j in self.job_runs])
        c.executemany("INSERT INTO schemas VALUES (?,?,?,?)", [(s["asset"], s["version"], s["ts"], json.dumps(s["columns"])) for s in self.schemas])
        c.executemany("INSERT INTO deployments VALUES (?,?,?,?,?)", [(d["ts"], d["service"], d["version"], d["author"], d["description"]) for d in self.deployments])
        c.executemany("INSERT INTO quota_usage VALUES (?,?,?,?)", [(q["ts"], q["resource"], round(q["used"], 1), q["limit"]) for q in self.quota])
        c.execute("CREATE INDEX ix_m ON metrics(asset, metric, ts)")
        con.commit()
        con.close()
        by_job = {}
        for l in sorted(self.logs, key=lambda x: x["ts"]):
            by_job.setdefault(l["job"], []).append(f"{l['ts']} {l['level']:<5} [{l['job']}] {l['message']}")
        for job, lines in by_job.items():
            with open(os.path.join(out, "logs", f"{job}.log"), "w") as f:
                f.write("\n".join(lines) + "\n")
        for job, cfg in self.configs.items():
            with open(os.path.join(out, "configs", f"{job}.json"), "w") as f:
                json.dump(cfg, f, indent=2)
        dump = {
            "config_history.json": sorted(self.config_changes, key=lambda x: x["ts"]),
            "repo_commits.json": sorted(self.commits, key=lambda x: x["ts"]),
            "lineage.json": {"nodes": [{"id": n, **m} for n, m in NODES.items()], "edges": [{"from": a, "to": b} for a, b in EDGES]},
            "calendar.json": self.calendar,
            "alert.json": self.alert,
            "past_incidents.json": PAST_INCIDENTS,
            "platform_meta.json": {"generated_at": ts(self.now), "window_start": ts(self.t0), "granularity": "1h"},
        }
        for name, obj in dump.items():
            with open(os.path.join(out, name), "w") as f:
                json.dump(obj, f, indent=2)


PAST_INCIDENTS = [
    {"id": "INC-101", "class": "schema", "summary": "Upstream API renamed field; staging nulls; revenue join dropped rows", "fix": "map new field, add schema contract"},
    {"id": "INC-117", "class": "pipeline", "summary": "Spark job OOM after executor memory reduced for cost savings", "fix": "revert memory, add load test"},
    {"id": "INC-122", "class": "auth", "summary": "Service account key rotated without updating secret consumer; 401s", "fix": "re-bind secret version"},
    {"id": "INC-130", "class": "api", "summary": "Vendor API throttled (429) after concurrency increase", "fix": "lower concurrency, add token bucket"},
    {"id": "INC-134", "class": "code", "summary": "Join key change caused fan-out duplicates in shipments mart", "fix": "restore composite key; uniqueness test"},
    {"id": "INC-141", "class": "sql", "summary": "Case-sensitive status filter dropped 95% of orders", "fix": "revert filter; add volume test"},
    {"id": "INC-150", "class": "gcp", "summary": "BigQuery slot quota exhausted by ad-hoc query; ETL failed", "fix": "separate reservation"},
    {"id": "INC-152", "class": "data_quality", "summary": "Source system sent NULL customer ids during their migration", "fix": "quarantine + vendor ticket"},
    {"id": "INC-155", "class": "false_alarm", "summary": "Volume spike from planned backfill paged on-call", "fix": "alert suppression for calendar events"},
    {"id": "INC-160", "class": "pipeline", "summary": "Upstream job failed, downstream freshness SLA breached", "fix": "retry policy"},
    {"id": "INC-163", "class": "schema", "summary": "Column type change int->string broke cast in staging", "fix": "schema registry"},
]


def generate(out: str, scenario: str = "random", seed: int | None = None, now: datetime | None = None,
             truth_path: str | None = None) -> dict:
    seed = seed if seed is not None else random.randrange(1_000_000)
    rng = random.Random(seed * 7 + 1)
    if scenario == "random":
        scenario = rng.choice(SCENARIOS)
    now = now or datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
    p = Platform(seed, now)
    truth = p.inject(scenario)
    truth["seed"] = seed
    p.write(out)
    if truth_path:
        os.makedirs(os.path.dirname(os.path.abspath(truth_path)), exist_ok=True)
        with open(truth_path, "w") as f:
            json.dump(truth, f, indent=2)
    return truth
