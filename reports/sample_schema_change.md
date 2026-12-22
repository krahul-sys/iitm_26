# RCA report: ALRT-63052

**Alert:** `mart.fct_revenue.row_count` = 545.1874 at 2026-12-21T18:12:00Z (row_count outside 0.6x-1.6x of same-hour median)

## 1. Observe and detect
- **Verdict:** INCIDENT 
- **Initial domain:** Data completeness / volume  |  **Severity:** SEV1 (tier-1 business asset impacted)
- **Impacted downstream:** dash.exec_revenue

## 2. Diagnosis
**Root cause:** Schema / data contract failure at raw.payments: schema change on raw.payments (removed ['order_id'], added ['order_ref']). Mechanism: upstream contract change -> column no longer mapped -> NULLs in key column -> joins downstream drop rows.

- **Failure class / domain:** schema / Schema / data contract
- **Where:** `raw.payments`   **When (onset):** 2026-12-21T17:00:00Z
- **Confidence:** 97% (HIGH)

### Causal chain
1. [2026-12-21T17:00:00Z] TRIGGER: schema change on raw.payments (removed ['order_id'], added ['order_ref'])
2. [2026-12-21T17:00:00Z] FAULT at raw.payments: upstream contract change
3. [2026-12-21T17:00:00Z] PROPAGATES to stg.payments: stg.payments.null_rate.order_id up 473.45x baseline since 2026-12-21T17:00:00Z (25h, ongoing; latest 0.9753 vs baseline 0.00206, max|z|=49.9)
4. [2026-12-21T18:00:00Z] PROPAGATES to mart.fct_revenue: mart.fct_revenue.row_count down 0.04x baseline since 2026-12-21T18:00:00Z (24h, ongoing; latest 546.8 vs baseline 1.291e+04, max|z|=9.6)
5. [2026-12-21T18:12:00Z] SYMPTOM: alert ALRT-63052 on mart.fct_revenue.row_count

### Supporting evidence (all retrieved by the agent)
| ID | Call | Tool | Weight | Finding |
|---|---|---|---|---|
| E06 | C069 | schema_history | +3.0 | raw.payments schema v1->v2 at 2026-12-21T17:00:00Z: removed ['order_id'], added ['order_ref'] |
| E07 | C069 | schema_history | +2.5 | NULL spike on stg.payments columns ['order_id'] matches columns removed upstream |
| E08 | C070 | search_logs | +1.5 | 25 schema-related log lines in transform_stg_payments, first: 2026-12-21T17:07:00Z WARN  [transform_stg_payments] column 'order_id' not found in raw.payments; defaulting to NULL (schema v2 detected) |

### Alternatives considered
| Hypothesis | Posterior | Why rejected |
|---|---|---|
| upstream_data_quality | 0.2% | Internal changes exist near onset (config=0, commits=0, schema=1) |
| job_failure_resource | 0.1% | All 27 recent runs of transform_stg_payments completed (no execution failure) |
| code_defect | 0.1% | No commits to transforms/stg_payments.py between 2026-12-20T17:00:00Z and 2026-12-21T18:00:00Z |
| api_rate_limit | 0.1% | No 429 / throttling in transform_stg_payments logs since onset |

## 3. Timeline
| Time (UTC) | Kind | Event |
|---|---|---|
| 2026-12-21T17:00:00Z | anomaly | stg.payments.null_rate.order_id up 473.45x baseline since 2026-12-21T17:00:00Z (25h, ongoing; latest 0.9753 vs baseline 0.00206, max/z/=49.9 |
| 2026-12-21T17:00:00Z | schema | raw.payments schema v2 |
| 2026-12-21T18:00:00Z | anomaly | mart.fct_revenue.row_count down 0.04x baseline since 2026-12-21T18:00:00Z (24h, ongoing; latest 546.8 vs baseline 1.291e+04, max/z/=9.6) |
| 2026-12-21T18:12:00Z | alert | ALRT-63052 fired on mart.fct_revenue.row_count |
| 2026-12-21T23:54:10Z | commit | 3367cc6 docs/runbook.md: refactor: tidy helpers (mei.l) |
| 2026-12-22T10:16:42Z | commit | a987d9b docs/runbook.md: refactor: tidy helpers (arjun.k) |

## 4. Recommended actions (for humans; the agent changes nothing)
- Map renamed column / pin schema version in the ingest contract
- Backfill affected partitions after fix
- Add schema-contract check that fails fast on column removal

**Similar past incidents:** INC-101 Upstream API renamed field; staging nulls; revenue join dropped rows; INC-163 Column type change int->string broke cast in staging

## 5. Read-only audit
- 95 tool calls, **0 writes**, blocked attempts: 0
- Platform fingerprint before `811280f8fba97ada` / after `811280f8fba97ada`: **UNCHANGED**
- Citation check: 3 cited evidence items, all resolved to real tool calls: True
