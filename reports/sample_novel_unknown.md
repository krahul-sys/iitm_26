# RCA report: ALRT-91341

**Alert:** `mart.fct_revenue.row_count` = 4994.4745 at 2026-12-22T13:12:00Z (row_count outside 0.6x-1.6x of same-hour median)

## 1. Observe and detect
- **Verdict:** INCIDENT 
- **Initial domain:** Data completeness / volume  |  **Severity:** SEV1 (tier-1 business asset impacted)
- **Impacted downstream:** dash.exec_revenue

## 2. Diagnosis
**Root cause:** UNEXPLAINED anomaly localised to stg.orders (onset 2026-12-22T12:00:00Z). No failure-class playbook found sufficient evidence; best partial match is upstream_data_quality at 19%. Human triage needed.

- **Failure class / domain:** unknown / Unknown (no playbook match)
- **Where:** `stg.orders`   **When (onset):** 2026-12-22T12:00:00Z
- **Confidence:** 19% (LOW)
- **Evidence caveat:** Evidence is not conclusive (confidence 19%). Missing: source-system logs / vendor confirmation of the bad records; no change event, error signature or quota signal explains the deviation; need partition-level row reconciliation, upstream system logs and scheduler/clock metrics. Runner-up: sql_defect (16%).

### Causal chain
1. [2026-12-22T12:00:00Z] FAULT at stg.orders: cause NOT established
2. [2026-12-22T12:00:00Z] PROPAGATES to mart.fct_revenue: mart.fct_revenue.row_count down 0.32x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 4582 vs baseline 1.411e+04, max|z|=6.5)
3. [2026-12-22T13:12:00Z] SYMPTOM: alert ALRT-91341 on mart.fct_revenue.row_count

### Supporting evidence (all retrieved by the agent)
| ID | Call | Tool | Weight | Finding |
|---|---|---|---|---|
| E16 | C087 | schema_history | +1.5 | No internal change (config, code, schema) touched stg.orders in window -> points to source data |

**Evidence against the winning hypothesis:** E15: No null/duplicate-rate anomaly on stg.orders

### Missing evidence
- source-system logs / vendor confirmation of the bad records
- no change event, error signature or quota signal explains the deviation; need partition-level row reconciliation, upstream system logs and scheduler/clock metrics

### Alternatives considered
| Hypothesis | Posterior | Why rejected |
|---|---|---|
| sql_defect | 16.5% | No commits to transforms/stg_orders.sql between 2026-12-21T12:00:00Z and 2026-12-22T13:00:00Z |
| schema_change | 10.0% | No schema version change on ['stg.orders', 'raw.orders'] between 2026-12-22T00:00:00Z and 2026-12-22T13:00:00Z |
| job_failure_resource | 10.0% | All 8 recent runs of transform_stg_orders completed (no execution failure) |
| api_rate_limit | 6.6% | No 429 / throttling in transform_stg_orders logs since onset |

## 3. Timeline
| Time (UTC) | Kind | Event |
|---|---|---|
| 2026-12-22T12:00:00Z | anomaly | mart.fct_revenue.row_count down 0.32x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 4582 vs baseline 1.411e+04, max/z/=6.5) |
| 2026-12-22T12:00:00Z | anomaly | stg.orders.row_count down 0.33x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 5190 vs baseline 1.576e+04, max/z/=6.6) |
| 2026-12-22T13:12:00Z | alert | ALRT-91341 fired on mart.fct_revenue.row_count |

## 4. Recommended actions (for humans; the agent changes nothing)
- Quarantine bad records
- Raise ticket with source owner
- Add not-null contract at ingestion

**Similar past incidents:** INC-152 Source system sent NULL customer ids during their migration

## 5. Read-only audit
- 95 tool calls, **0 writes**, blocked attempts: 0
- Platform fingerprint before `d0d22173f303517c` / after `d0d22173f303517c`: **UNCHANGED**
- Citation check: 1 cited evidence items, all resolved to real tool calls: True
