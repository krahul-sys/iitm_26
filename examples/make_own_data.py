"""Writes examples/own_data: one incident on a small platform, exported the way other tools export things.

Other column names, other time formats, CSV and JSON lines instead of our own files, and some sources missing.
The agent reads it through `sources.json`, without a line of code. The tests use the same exporter to check
that the answer stays the same when only the format changes.

    python examples/make_own_data.py            (re-creates the example)
    python -m rca_agent check-data examples/own_data
    python -m rca_agent investigate --data examples/own_data
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from rca_agent.connectors import SnapshotConnector     # noqa: E402
from rca_agent.simulator import generate               # noqa: E402
from rca_agent.timeutil import parse, shift            # noqa: E402

CHECKS = {"row_count": "rows_loaded", "freshness_min": "lag_minutes", "duplicate_rate": "duplicates", "error_count": "errors", "job_duration_s": "runtime_seconds"}


def export(snapshot: str, out: str, days: int = 28, commits: bool = True) -> None:
    s = SnapshotConnector(snapshot)
    alert, lineage = s.alert(), s.lineage()
    jobs = [n["job"] for n in lineage["nodes"] if n.get("job")]
    last = s.series(alert["asset"], alert["metric"])[-1][0]
    since = shift(last, days=-days)
    names, epoch = dict(CHECKS), lambda ts: int(parse(ts).replace(tzinfo=timezone.utc).timestamp())
    for sub in ("", "logs"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)

    def write(name, data):
        with open(os.path.join(out, name), "w", encoding="utf-8", newline="\n") as f:
            if name.endswith(".jsonl"):
                f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in data)
            else:
                json.dump(data, f, indent=1, ensure_ascii=False)

    with open(os.path.join(out, "table_checks.csv"), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["measured_at", "table_name", "check", "result"])
        for n in lineage["nodes"]:
            for m in s.metric_names(n["id"]):
                names.setdefault(m, m.replace("null_rate.", "empty:") if m.startswith("null_rate.") else m)
                w.writerows([epoch(ts), n["id"], names[m], f"{v:.6g}"] for ts, v in s.series(n["id"], m, since))
    write("dag_runs.jsonl", [{"dag": r["job"], "began": r["start_ts"].replace("Z", "+00:00"), "finished": (r["end_ts"] or "").replace("Z", "+00:00"), "state": {"SUCCESS": "success", "FAILED": "failed", "PARTIAL": "upstream_partial"}[r["status"]], "exception": r["error"]}
                            for j in jobs for r in s.job_runs(j, since)])
    for j in jobs:
        with open(os.path.join(out, "logs", f"{j}.log"), "w", encoding="utf-8", newline="\n") as f:
            f.writelines(f"[{ln[:10]} {ln[11:19]},000] {ln[21:]}\n" for ln in s.log_lines(j, since))
    with open(os.path.join(out, "config_audit.csv"), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["when", "path", "setting", "before", "after", "who", "ticket"])
        w.writerows([c["ts"][:19].replace("T", " "), c["file"], c["key"], c["old"], c["new"], c["author"], c.get("ticket")] for c in s.changes(since))
    write("job_settings.json", [s.job_config(j) for j in jobs])
    write("schema_versions.jsonl", [{"table": v["asset"], "valid_from": v["ts"], "columns": v["columns"], "version": v.get("version")} for n in lineage["nodes"] for v in s.schema_history(n["id"])])
    path = os.path.join(out, "cloud_quota.sqlite")
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE usage (hour TEXT, name TEXT, used REAL, allowed REAL)")
    db.executemany("INSERT INTO usage VALUES (?, ?, ?, ?)", [(q["ts"], q["resource"], q["used"], q["quota_limit"]) for q in s.quota(shift(last, days=-3))])
    db.commit()
    db.close()
    if commits:
        write("commits.json", s.commits(since))
    write("releases.jsonl", s.deployments(since))
    write("provider_status.json", s.status_feed())
    write("lineage.json", lineage)
    write("alert.json", {"rule": alert["alert_id"], "fired": alert["ts"].replace("Z", "+00:00"), "table": alert["asset"], "check": names[alert["metric"]], "value": alert["value"], "why": alert["condition"]})
    s.close()
    write("sources.json", {
        "about": "Tells Sherlock-RCA where everything is and what the columns are called. See docs/BRING_YOUR_OWN_DATA.md",
        "alert": {"path": "alert.json", "columns": {"alert_id": "rule", "ts": "fired", "asset": "table", "metric": "check", "condition": "why"}, "values": {"metric": {v: k for k, v in names.items()}}},
        "lineage": {"path": "lineage.json"},
        "metrics": {"format": "csv", "path": "table_checks.csv", "columns": {"ts": "measured_at", "asset": "table_name", "metric": "check", "value": "result"}, "values": {"metric": {v: k for k, v in names.items()}}},
        "job_runs": {"format": "jsonl", "path": "dag_runs.jsonl", "columns": {"job": "dag", "start_ts": "began", "end_ts": "finished", "status": "state", "error": "exception"},
                     "values": {"status": {"success": "SUCCESS", "failed": "FAILED", "upstream_partial": "PARTIAL"}}},
        "logs": {"format": "text", "path": "logs/{job}.log"},
        "changes": {"format": "csv", "path": "config_audit.csv", "columns": {"ts": "when", "file": "path", "key": "setting", "old": "before", "new": "after", "author": "who"}},
        "configs": {"path": "job_settings.json"},
        "commits": {"path": "commits.json"} if commits else {"format": "git", "path": "repo"},
        "deployments": {"format": "jsonl", "path": "releases.jsonl"},
        "schemas": {"format": "jsonl", "path": "schema_versions.jsonl", "columns": {"asset": "table", "ts": "valid_from"}},
        "quota": {"format": "sqlite", "path": "cloud_quota.sqlite", "query": "SELECT hour AS ts, name AS resource, used, allowed AS quota_limit FROM usage"},
        "status_feed": {"path": "provider_status.json"},
    })


if __name__ == "__main__":
    folder, target = tempfile.mkdtemp(), os.path.join(HERE, "own_data")
    try:
        truth = generate(folder, "rate_limited", 12, layout="classic", decoys=True, hostile=True)
        shutil.rmtree(target, ignore_errors=True)
        export(folder, target, days=15)
        print(f"wrote {target} ({datetime.now():%H:%M}); the hidden cause is: {truth['faults'][0]['trigger']}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
