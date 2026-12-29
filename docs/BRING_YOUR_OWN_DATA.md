# Run the agent on your own data

The agent does not care which tools you use. It asks 15 kinds of questions, and a small file called
`sources.json` says where the answers are and what your columns are called. No code is needed.

A complete, working example is in [`examples/own_data`](../examples/own_data):

```
python -m rca_agent check-data  examples/own_data      # is everything readable?
python -m rca_agent investigate --data examples/own_data
python -m rca_agent serve       --data examples/own_data      # or watch it in the console: pick "My own data"
```

## Two files you need

**`alert.json`**: what the monitor complained about.

```json
{"alert_id": "ALRT-1", "ts": "2026-12-08T00:12:00Z", "asset": "mart.fct_revenue", "metric": "row_count", "condition": "54% of normal"}
```

**`lineage.json`**: what feeds what. `job` is the name used in the run history and the logs, `code` is the file that builds the table.

```json
{"nodes": [{"id": "src.orders_api", "type": "source", "host": "orders.partner.example"},
           {"id": "raw.orders", "type": "table", "job": "ingest_orders", "code": "ingestion/orders.py", "owner": "team-orders", "tier": 2},
           {"id": "dash.revenue", "type": "dashboard"}],
 "edges": [{"from": "src.orders_api", "to": "raw.orders"}, {"from": "raw.orders", "to": "dash.revenue"}]}
```

## `sources.json`

One entry per kind of data. `columns` maps our field to your column. `values` renames values.

```json
{
  "alert":   {"path": "alert.json"},
  "lineage": {"path": "lineage.json"},
  "metrics": {"format": "csv", "path": "exports/checks_*.csv",
              "columns": {"ts": "measured_at", "asset": "table_name", "metric": "check", "value": "result"},
              "values":  {"metric": {"rows_loaded": "row_count", "lag_minutes": "freshness_min", "empty:order_id": "null_rate.order_id"}}},
  "job_runs": {"format": "jsonl", "path": "dag_runs.jsonl",
               "columns": {"job": "dag", "start_ts": "began", "status": "state", "error": "exception"},
               "values":  {"status": {"success": "SUCCESS", "failed": "FAILED"}}},
  "logs":    {"format": "text", "path": "logs/{job}.log"},
  "commits": {"format": "git", "path": "../my-pipelines"},
  "quota":   {"format": "sqlite", "path": "usage.sqlite", "query": "SELECT hour AS ts, name AS resource, used, allowed AS quota_limit FROM usage"}
}
```

| Kind | Fields the agent needs | Good to have |
|---|---|---|
| `alert` | `asset`, `metric`, `ts` | `alert_id`, `condition`, `value` |
| `lineage` | `nodes` (`id`, `type`), `edges` (`from`, `to`) | `job`, `code`, `owner`, `tier` (1 = business critical), `host`, `system` |
| `metrics` | `ts`, `asset`, `metric`, `value`, one value per hour, 28 days are best | |
| `job_runs` | `start_ts`, `job`, `status` (`SUCCESS`, `FAILED`, `PARTIAL`) | `error`, `end_ts` |
| `logs` | one text file per job, or `ts`, `job`, `line` | |
| `changes` | `ts`, `file`, `key` | `old`, `new`, `ticket` |
| `configs` | `job` and its settings | |
| `commits` | a git repository, or `ts`, `sha`, `files` | `message`, `diff` |
| `deployments` | `ts`, `service` | `version`, `description` |
| `schemas` | `asset`, `ts`, `columns` | `version` |
| `quota` | `ts`, `resource`, `used`, `quota_limit` | |
| `status_feed` | `provider`, `service`, `region`, `start`, `summary` | `end` |
| `calendar` | `start`, `end`, `type`, `assets`, `description` | |
| `tickets` | `id`, `title`, `text` | |
| `incidents` | `id`, `class`, `summary` | |

**Metric names the agent knows:** `row_count`, `freshness_min`, `null_rate.<column>`, `duplicate_rate`, `error_count`,
`job_duration_s`, `api_error_rate`, `api_latency_ms`, `query_error_rate`, `backlog_messages`. Others are compared
with their own history too, but no playbook looks for them by name.

**Formats:** `json` (default), `jsonl`, `csv`, `sqlite`, `text` (logs), `git`.
**Times:** ISO with or without an offset, `YYYY-MM-DD HH:MM:SS` (read as UTC), or Unix time in seconds or milliseconds.

## What if something is missing?

Leave it out. The agent carries on, names what it could not read in the package, and lowers its confidence. "Could
not look" is never treated as "nothing there".

## Live systems instead of exports

Subclass `Connector` in [`rca_agent/connectors.py`](../rca_agent/connectors.py) and answer the same questions with a
read-only account. Everything above it stays the same: masking, limits, the audit trail and the read-only guard.

| Source | Role to give the agent, and no more |
|---|---|
| BigQuery | `roles/bigquery.dataViewer` on the monitoring dataset and `roles/bigquery.jobUser` |
| Cloud Logging | `roles/logging.viewer` |
| Cloud Composer / Airflow | the `Viewer` role on the REST API |
| GitHub | a fine-grained token with read access to contents |
| Secret Manager | none: the agent needs version names, never secret values |

A live connector needs the network, which the runtime guard blocks by default. Open it for exactly the call that
needs it with `with agent.guard.network():`, as `llm.py` does.
