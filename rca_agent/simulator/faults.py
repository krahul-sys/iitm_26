"""What can go wrong. Each fault picks a random place, time and size, leaves the traces a real one would leave,
and returns the ground truth. The truth is only used to score the agent afterwards.
"""
from __future__ import annotations

import statistics
from datetime import timedelta

from ..timeutil import fmt
from .platform import HOURS, Platform
from .wording import CODE_DEFECTS, SQL_DEFECTS, UNKNOWN

RENAMES = {"customer_id": "cust_id", "order_id": "order_ref", "amount": "amount_cents", "shipment_id": "shipment_no", "hub_id": "hub_code",
           "account_id": "acct_id", "status": "status_code", "vehicle_id": "vehicle_ref", "driver_id": "driver_ref", "zone_id": "zone_code"}


def _minutes_before(p: Platform, start: int, lo=8, hi=50):
    return p.hours[start] - timedelta(minutes=p.r.randint(lo, hi))


# --------------------------------------------------------------------- pipeline
def oom_after_memory_cut(p, node, start):
    job, (key, normal) = p.nodes[node]["job"], p.keys["memory"]
    new = max(1, normal // p.r.choice([4, 8]))
    p.change(_minutes_before(p, start), f"configs/{job}.json", key, normal, new, f"COST-{p.r.randint(100, 999)}", "Cut compute cost of batch jobs",
             "Finance asked for 30% lower compute spend on batch jobs this quarter.")
    p.configs[job][key] = new
    text = p.error("oom")
    p.fail_runs(job, start, "FAILED", text)
    p.errors(job, start, text, 2)
    p.set(node, "error_count", start, lambda v, k: p.r.uniform(3, 6))
    p.stop(node, start)
    return "pipeline", f"{key} {normal} -> {new} on {job}", {"kind": "config", "file": f"configs/{job}.json", "key": key, "to": normal}


def schedule_paused(p, node, start):
    job, (key, normal, paused) = p.nodes[node]["job"], p.keys["schedule"]
    p.change(_minutes_before(p, start), f"configs/{job}.json", key, normal, paused, f"OPS-{p.r.randint(100, 999)}", "Pause jobs for maintenance",
             "Pause during the storage migration and resume afterwards.")
    p.configs[job][key] = paused
    p.job_runs = [x for x in p.job_runs if x["job"] != job or x["_i"] < start]
    p.logs = [x for x in p.logs if x[1] != job or x[0] < fmt(p.hours[start])]
    p.stop(node, start)
    return "pipeline", f"{key} set to {paused!r} on {job}", {"kind": "config", "file": f"configs/{job}.json", "key": key, "to": normal}


# --------------------------------------------------------------------- schema
def _schema_fault(p, node, start, column, columns, types, text, kind):
    src, consumers = p.layout.source_of(node), [c for c in p.layout.children(node) if column in p.nodes[c]["key_columns"]]
    p.schema(node, 2, p.hours[start], columns, types)
    p.schema(src, 2, p.hours[start] - timedelta(minutes=20), columns, types)
    for c in consumers:
        p.set(c, f"null_rate.{column}", start, lambda v, k: p.r.uniform(0.95, 1.0))
        p.errors(p.nodes[c]["job"], start, text, 1, "WARN")
        p.scale(c, start, p.r.uniform(0.02, 0.15), skip_origin=True)
    return "schema", f"{kind} of {column} on {node}", {"kind": "schema", "asset": node, "column": column}


def column_renamed(p, node, start):
    column = p.r.choice(_shared_columns(p, node))
    new = RENAMES.get(column, column + "_v2")
    columns = [new if c == column else c for c in p.nodes[node]["key_columns"]]
    return _schema_fault(p, node, start, column, columns, None, p.error("schema_missing", col=column, table=node), "rename")


def type_changed(p, node, start):
    column = p.r.choice(_shared_columns(p, node))
    old, new = ("NUMERIC", "STRING") if column in ("amount", "rate", "quantity", "distance_km", "duty_amount") else ("STRING", "STRUCT")
    text = p.error("schema_type", col=column, old=new, new=old)
    return _schema_fault(p, node, start, column, p.nodes[node]["key_columns"], {column: new}, text, "type change")


def _shared_columns(p, node):
    below = {c for n in p.layout.children(node) for c in p.nodes[n].get("key_columns", [])}
    return [c for c in p.nodes[node]["key_columns"][1:] if c in below] or p.nodes[node]["key_columns"][:1]


# --------------------------------------------------------------------- SQL and code
def _bad_commit(p, node, start, message, old, new, factor, dups, klass):
    job, code, when = p.nodes[node]["job"], p.nodes[node]["code"], _minutes_before(p, start, 12, 55)
    others = [x for x in p.layout.parents(node)] + ["dim_customer"]
    values = {"key": p.nodes[node]["key_columns"][0], "other": others[1 if len(others) > 2 else 0]}
    old, new = old.format(**values), new.format(**values)
    c = p.commit(when, message, [code], f"--- a/{code}\n+++ b/{code}\n@@ -12,3 +12,3 @@\n-{old}\n+{new}")
    p.deploy(when + timedelta(minutes=p.r.randint(3, 8)), job, c["sha"])
    p.scale(node, start, factor, duplicates=dups)
    return klass, f"commit {c['sha']} on {code}", {"kind": "commit", "sha": c["sha"]}


def sql_defect(p, node, start):
    message, old, new, span = p.r.choice(SQL_DEFECTS)
    return _bad_commit(p, node, start, message, old, new, p.r.uniform(*span), False, "sql")


def code_defect(p, node, start):
    message, old, new, span, dups = p.r.choice(CODE_DEFECTS)
    return _bad_commit(p, node, start, message, old, new, p.r.uniform(*span), dups, "code")


def dependency_upgrade(p, node, start):
    job, when = p.nodes[node]["job"], _minutes_before(p, start, 12, 55)
    folder = p.nodes[node]["code"].rsplit("/", 1)[0]
    file, lib = f"{folder}/requirements.txt", p.r.choice(["pandas==2.3.1|pandas==3.0.0", "pyarrow==17.0.0|pyarrow==21.0.0", "dateutil==2.8|dateutil==3.0"])
    old, new = lib.split("|")
    c = p.commit(when, "chore: upgrade libraries", [file], f"--- a/{file}\n+++ b/{file}\n@@ -3,1 +3,1 @@\n-{old}\n+{new}")
    p.deploy(when + timedelta(minutes=p.r.randint(3, 8)), job, c["sha"])
    text = p.error("crash")
    p.fail_runs(job, start, "FAILED", text)
    p.errors(job, start, text, 2)
    p.set(node, "error_count", start, lambda v, k: p.r.uniform(2, 5))
    p.stop(node, start)
    return "code", f"commit {c['sha']} upgraded {new}", {"kind": "commit", "sha": c["sha"]}


# --------------------------------------------------------------------- access
def credential_rotated(p, node, start):
    job, key = p.nodes[node]["job"], p.keys["credential"]
    old = p.configs[job][key]
    new = old.replace("/3", "/4")
    p.change(_minutes_before(p, start, 5, 40), f"configs/{job}.json", key, old, new, f"SEC-{p.r.randint(100, 999)}", "Quarterly key rotation",
             "Rotate service account keys older than 90 days.")
    p.configs[job][key] = new
    return _locked_out(p, node, start, "auth", f"{key} {old} -> {new}", {"kind": "config", "file": f"configs/{job}.json", "key": key, "to": old})


def iam_role_removed(p, node, start):
    job = p.nodes[node]["job"]
    key = f"roles/bigquery.dataEditor:serviceAccount:{job}"
    p.change(_minutes_before(p, start, 5, 40), "iam/policy.json", key, "granted", "removed", f"SEC-{p.r.randint(100, 999)}", "Remove unused permissions",
             "Access review: remove roles that look unused.")
    return _locked_out(p, node, start, "permission", f"role removed from {job}", {"kind": "config", "file": "iam/policy.json", "key": key, "to": "granted"})


def network_blocked(p, node, start):
    host = p.nodes[p.layout.source_of(node)]["host"]
    key = f"egress.allow:{host}"
    p.change(_minutes_before(p, start, 5, 40), "network/firewall.json", key, "443/tcp", "removed", f"NET-{p.r.randint(100, 999)}", "Tidy up firewall rules",
             "Remove outbound rules nobody claimed.")
    return _locked_out(p, node, start, "network", f"egress to {host} removed", {"kind": "config", "file": "network/firewall.json", "key": key, "to": "443/tcp"}, host=host)


def _locked_out(p, node, start, kind, trigger, fix, **values):
    job, text = p.nodes[node]["job"], p.error(kind, **values)
    p.fail_runs(job, start, "FAILED", text)
    p.errors(job, start, text, 2)
    p.set(node, "error_count", start, lambda v, k: p.r.uniform(2, 4))
    p.stop(node, start)
    return "auth", trigger, fix


# --------------------------------------------------------------------- external APIs
def rate_limited(p, node, start):
    job, (key, normal), src = p.nodes[node]["job"], p.keys["concurrency"], p.layout.source_of(node)
    new = normal * p.r.choice([4, 6, 8])
    p.change(_minutes_before(p, start), f"configs/{job}.json", key, normal, new, f"PERF-{p.r.randint(100, 999)}", "Speed up ingestion",
             "Load finishes too late for the 06:00 report. Raise parallel requests.")
    p.configs[job][key] = new
    text = p.error("rate_limit", host=p.nodes[src]["host"])
    p.fail_runs(job, start, "PARTIAL", f"partial load: {text}")
    p.errors(job, start, text, 3, "WARN")
    p.set(src, "api_error_rate", start, lambda v, k: p.r.uniform(0.35, 0.6))
    p.set(src, "api_latency_ms", start, lambda v, k: v * p.r.uniform(2.5, 4))
    p.scale(node, start, p.r.uniform(0.2, 0.5))
    return "api", f"{key} {normal} -> {new} on {job}", {"kind": "config", "file": f"configs/{job}.json", "key": key, "to": normal}


def vendor_outage(p, node, start):
    job, src = p.nodes[node]["job"], p.layout.source_of(node)
    text = p.error("vendor_down", host=p.nodes[src]["host"])
    p.fail_runs(job, start, "FAILED", text)
    p.errors(job, start, text, 3)
    p.set(src, "api_error_rate", start, lambda v, k: p.r.uniform(0.8, 1.0))
    p.set(src, "api_latency_ms", start, lambda v, k: v * p.r.uniform(4, 9))
    p.stop(node, start)
    if p.r.random() < 0.7:                                       # partners do not always admit it
        p.status.append({"provider": p.nodes[src]["host"], "service": p.nodes[src]["system"], "region": "global", "start": fmt(p.hours[start]),
                         "end": None, "summary": "We are investigating elevated error rates"})
    return "api", f"{p.nodes[src]['host']} is down", {"kind": "wait", "on": src}


# --------------------------------------------------------------------- cloud
def quota_exhausted(p, node, start):
    job = p.nodes[node]["job"]
    for q in p.quota:
        if q["resource"] == "bigquery.slots" and q["ts"] >= fmt(p.hours[start]):
            q["used"] = q["limit"] * p.r.uniform(1.0, 1.02)
    text = p.error("quota", resource="bigquery.slots")
    p.fail_runs(job, start, "FAILED", text)
    p.errors(job, start, text, 2)
    p.set(node, "job_duration_s", start, lambda v, k: v * 4)
    p.set(node, "error_count", start, lambda v, k: p.r.uniform(2, 4))
    p.stop(node, start)
    return "gcp", "bigquery.slots quota exhausted", {"kind": "quota", "resource": "bigquery.slots"}


def cloud_incident(p, node, start):
    job, region = p.nodes[node]["job"], p.r.choice(["us-central1", "asia-south1", "europe-west4"])
    text = p.error("cloud_down", region=region)
    p.fail_runs(job, start, "FAILED", text)
    p.errors(job, start, text, 2)
    p.set(node, "error_count", start, lambda v, k: p.r.uniform(2, 5))
    p.stop(node, start)
    p.status.append({"provider": "Google Cloud", "service": "BigQuery", "region": region, "start": fmt(p.hours[start] - timedelta(minutes=p.r.randint(5, 30))),
                     "end": None, "summary": "Elevated job failures. Engineers are investigating."})
    return "gcp", f"BigQuery incident in {region}", {"kind": "wait", "on": "BigQuery"}


# --------------------------------------------------------------------- source data
def source_nulls(p, node, start):
    column = p.r.choice(_shared_columns(p, node))
    rate = p.r.uniform(0.4, 0.85)
    for n in [node, *p.layout.children(node)]:
        p.set(n, f"null_rate.{column}", start, lambda v, k: rate * p.r.uniform(0.92, 1.05))
    p.scale(node, start, 1 - rate * p.r.uniform(0.85, 1.0), skip_origin=True)
    p.errors(p.nodes[node]["job"], start, p.error("null_check", col=column, table=node), 1, "WARN")
    return "data_quality", f"source sends empty {column}", {"kind": "quarantine", "asset": node, "column": column}


def source_duplicates(p, node, start):
    column = p.nodes[node]["key_columns"][0]
    p.scale(node, start, p.r.uniform(1.7, 2.6), duplicates=True)
    p.errors(p.nodes[node]["job"], start, p.error("dup_check", col=column, table=node), 1, "WARN")
    return "data_quality", f"source sends the same {column} twice", {"kind": "quarantine", "asset": node, "column": column}


# --------------------------------------------------------------------- nobody wrote a playbook for this one
def silent_loss(p, node, start):
    """Rows land in the wrong partition because of clock skew. No error, no change record, no signature."""
    p.scale(node, start, p.r.uniform(0.2, 0.4))
    return "unknown", "clock skew (no playbook exists)", {"kind": "none"}


def unknown_with_hint(kind):
    """Like silent_loss, but the job mentions something odd in passing. No error, no failed run, no change record, and no playbook knows the words."""
    def fault(p, node, start):
        what, meaning, lines = UNKNOWN[kind]
        level, text = p.r.choice(lines)
        source = (p.layout.source_of(node) or node).split(".")[-1]
        text = text.format(n=p.r.randint(2, 9) * 1000 + p.r.randint(1, 999), s=p.r.randint(3000, 4200), k=p.r.choice([3, 4, 5]), pid=p.r.randint(2000, 9999), h=p.r.randint(2, 19), d=p.r.randint(12, 60),
                           table=node.split(".")[-1], source=source.replace("_", "-"), later=fmt(p.hours[start] + timedelta(days=p.r.randint(20, 300))), day=fmt(p.hours[start])[:10])
        p.scale(node, start, p.r.uniform(0.15, 0.45))
        p.errors(p.nodes[node]["job"], start, text, 1, level)
        return "unknown", f"{what} (no playbook exists)", {"kind": "none"}, {"clue": text, "meaning": meaning}
    return fault


def _shares_a_column(y):
    """Ingestion tables with a non-id column that a table downstream also uses, so a schema change has an effect."""
    return [n for n in y.ingestion() if any(c in y.nodes[d].get("key_columns", []) for d in y.children(n) for c in y.nodes[n]["key_columns"][1:])]


# name -> (function, which tables it can hit)
FAULTS = {
    "oom_after_memory_cut": (oom_after_memory_cut, lambda y: y.tables()),
    "schedule_paused": (schedule_paused, lambda y: y.tables()),
    "column_renamed": (column_renamed, lambda y: _shares_a_column(y)),
    "type_changed": (type_changed, lambda y: _shares_a_column(y)),
    "sql_defect": (sql_defect, lambda y: y.transforms(".sql")),
    "code_defect": (code_defect, lambda y: y.transforms(".py")),
    "dependency_upgrade": (dependency_upgrade, lambda y: y.transforms(".py")),
    "credential_rotated": (credential_rotated, lambda y: y.ingestion()),
    "iam_role_removed": (iam_role_removed, lambda y: y.tables()),
    "network_blocked": (network_blocked, lambda y: y.ingestion("api", "files")),
    "rate_limited": (rate_limited, lambda y: y.ingestion("api")),
    "vendor_outage": (vendor_outage, lambda y: y.ingestion("api")),
    "quota_exhausted": (quota_exhausted, lambda y: y.transforms()),
    "cloud_incident": (cloud_incident, lambda y: y.transforms()),
    "source_nulls": (source_nulls, lambda y: y.ingestion()),
    "source_duplicates": (source_duplicates, lambda y: y.ingestion()),
    "silent_loss": (silent_loss, lambda y: y.transforms()),
}
NOVEL = {f"unknown_{kind}": (unknown_with_hint(kind), lambda y: y.tables()) for kind in UNKNOWN}      # not part of the benchmark; see trial.py and the console
FALSE_ALARMS = ["planned_backfill", "transient_blip", "quiet_weekend"]
SPECIAL = ["fault_during_maintenance", "two_faults"]
SCENARIOS = [*FAULTS, *FALSE_ALARMS, *SPECIAL]
ALIASES = {"schema_change": "column_renamed", "job_resource_config": "oom_after_memory_cut", "auth_failure": "credential_rotated",
           "api_rate_limit": "rate_limited", "cloud_quota": "quota_exhausted", "upstream_data_quality": "source_nulls",
           "false_alarm_planned": "planned_backfill", "false_alarm_transient": "transient_blip", "novel_unknown": "silent_loss"}


# --------------------------------------------------------------------- the platform's own simple monitor
def monitor(p: Platform, start: int, watch: list[str]) -> dict:
    """Fixed thresholds against the last 7 days, like most platforms have. It raises the alert and knows nothing about causes."""
    for i in range(start, HOURS):
        for n in watch:
            m = {k: s for (a, k), s in p.metrics.items() if a == n}
            normal = statistics.median(m["row_count"][i - 24 * d] for d in range(1, 8)) or 1
            ratio = m["row_count"][i] / normal
            if m["freshness_min"][i] > 180:
                return _alert(p, i, n, "freshness_min", m["freshness_min"][i], "older than 180 minutes")
            if ratio < 0.6 or ratio > 1.6:
                return _alert(p, i, n, "row_count", m["row_count"][i], f"{ratio:.0%} of the 7-day median for this hour (allowed 60% to 160%)")
            for k in m:
                if k.startswith(("null_rate", "duplicate_rate")) and m[k][i] > 0.05:
                    return _alert(p, i, n, k, m[k][i], "above 5%")
    return {}


def _alert(p, i, asset, metric, value, condition):
    return {"alert_id": f"ALRT-{p.r.randint(10000, 99999)}", "ts": fmt(p.hours[i] + timedelta(minutes=12)), "asset": asset, "metric": metric,
            "value": round(value, 4), "condition": condition, "source": "threshold-monitor"}


# --------------------------------------------------------------------- inject
def inject(p: Platform, scenario: str) -> dict:
    r, y = p.r, p.layout
    start = HOURS - r.randint(6, 30)
    truth, known = {"scenario": scenario, "faults": []}, {**FAULTS, **NOVEL}

    def run(name, node, at):
        klass, trigger, fix, *extra = known[name][0](p, node, at)
        truth["faults"].append({"fault": name, "class": klass, "where": node, "start": fmt(p.hours[at]), "trigger": trigger, "fix": fix, **(extra[0] if extra else {})})
        return node

    if scenario in known:
        node = run(scenario, r.choice(known[scenario][1](y)), start)
        watch = [n for n in y.reports() if n == node or n in y.descendants(node)] or [node]
    elif scenario == "fault_during_maintenance":            # a real fault that a planned event could be mistaken for
        name = r.choice(["credential_rotated", "oom_after_memory_cut", "sql_defect", "rate_limited"])
        node = run(name, r.choice(FAULTS[name][1](y)), start)
        watch = [n for n in y.reports() if n == node or n in y.descendants(node)] or [node]
        p.calendar.append({"start": fmt(p.hours[start] - timedelta(hours=2)), "end": fmt(p.now + timedelta(hours=8)), "type": "backfill",
                           "assets": [watch[0]], "description": f"planned backfill of {watch[0]}"})
    elif scenario == "two_faults":
        target = next(n for n in sorted(y.reports(), key=lambda n: -len(y.parents(n))) if len(y.parents(n)) >= 2)
        sides = [[a, *y.ancestors(a)] for a in y.parents(target)]
        r.shuffle(sides)
        used: list[str] = []
        for at, side in zip((start, min(HOURS - 5, start + r.randint(0, 2))), sides):
            free = [(f, n) for f in ("credential_rotated", "oom_after_memory_cut", "sql_defect", "code_defect", "column_renamed", "rate_limited", "network_blocked")
                    for n in FAULTS[f][1](y) if n in side and f not in [x["fault"] for x in truth["faults"]]
                    and not any(n == u or n in y.ancestors(u) or n in y.descendants(u) for u in used)]
            if free:
                name, node = r.choice(free)
                used.append(run(name, node, at))
        watch = [target]
    elif scenario == "planned_backfill":
        node = r.choice(y.reports())
        p.calendar.append({"start": fmt(p.hours[start] - timedelta(hours=1)), "end": fmt(p.now + timedelta(hours=6)), "type": "backfill",
                           "assets": [node], "description": f"planned backfill of {node} for the last 90 days"})
        p.set(node, "row_count", start, lambda v, k: v * r.uniform(2.5, 4.0))
        watch = [node]
    elif scenario == "transient_blip":
        node = r.choice(y.reports())
        p.set(node, "row_count", start, lambda v, k: v * 0.4, start + 1)
        watch = [node]
    elif scenario == "quiet_weekend":
        start = next(i for i in range(HOURS - 1, 0, -1) if p.hours[i].weekday() == 5 and p.hours[i].hour in range(6, 12) and i < HOURS - 2)
        watch = [r.choice(y.reports())]
    else:
        raise ValueError(f"unknown scenario {scenario!r}")

    p.alert = monitor(p, start, watch)
    if not p.alert:                                          # too small for the report level: the table itself is monitored
        p.alert = monitor(p, start, [truth["faults"][0]["where"]]) if truth["faults"] else {}
    if not p.alert:
        n = truth["faults"][0]["where"] if truth["faults"] else watch[0]
        p.alert = _alert(p, min(HOURS - 1, start + 2), n, "row_count", p.metrics[n, "row_count"][min(HOURS - 1, start + 2)], "raised by hand")
    truth["false_alarm"] = scenario in FALSE_ALARMS
    truth["class"] = "false_alarm" if truth["false_alarm"] else truth["faults"][0]["class"]
    truth["where"] = [f["where"] for f in truth["faults"]]
    return truth
