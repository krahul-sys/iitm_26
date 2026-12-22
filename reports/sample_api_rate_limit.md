# RCA report: ALRT-93335

**Alert:** `mart.fct_revenue.row_count` = 4047.6699 at 2026-12-22T15:12:00Z (row_count outside 0.6x-1.6x of same-hour median)

## 1. Observe and detect
- **Verdict:** INCIDENT 
- **Initial domain:** Data completeness / volume  |  **Severity:** SEV1 (tier-1 business asset impacted)
- **Impacted downstream:** dash.exec_revenue

## 2. Diagnosis
**Root cause:** External API / dependency failure at raw.orders: max_concurrency raised 4->64. Mechanism: client exceeds provider rate limit -> requests rejected (429) -> partial extraction -> volume drop downstream.

- **Failure class / domain:** api / External API / dependency
- **Where:** `raw.orders`   **When (onset):** 2026-12-22T12:00:00Z
- **Confidence:** 97% (HIGH)

### Causal chain
1. [2026-12-22T11:32:00Z] TRIGGER: max_concurrency raised 4->64
2. [2026-12-22T12:00:00Z] FAULT at raw.orders: client exceeds provider rate limit
3. [2026-12-22T12:00:00Z] PROPAGATES to stg.orders: stg.orders.row_count down 0.26x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 4161 vs baseline 1.579e+04, max|z|=7.4)
4. [2026-12-22T12:00:00Z] PROPAGATES to mart.fct_revenue: mart.fct_revenue.row_count down 0.24x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 3482 vs baseline 1.463e+04, max|z|=7.4)
5. [2026-12-22T15:12:00Z] SYMPTOM: alert ALRT-93335 on mart.fct_revenue.row_count

### Supporting evidence (all retrieved by the agent)
| ID | Call | Tool | Weight | Finding |
|---|---|---|---|---|
| E13 | C078 | metric_series | +1.5 | Source API degraded: src.orders_api.api_error_rate up 271.32x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 0.5562 vs baseline 0.00205, max/z/=11.8) |
| E14 | C079 | metric_series | +1.5 | Source API degraded: src.orders_api.api_latency_ms up 3.08x baseline since 2026-12-22T12:00:00Z (5h, intermittent; latest 480.5 vs baseline 205.9, max/z/=5.8) |
| E15 | C080 | search_logs | +2.5 | 18 throttling responses in ingest_orders since onset; first: 2026-12-22T12:05:00Z WARN  [ingest_orders] HTTP 429 Too Many Requests; backing off |
| E16 | C081 | config_changes | +2.0 | Client config max_concurrency: 4 -> 64 at 2026-12-22T11:32:00Z by priya.n (PERF-295) |
| E17 | C082 | job_runs | +0.8 | 6 PARTIAL loads of ingest_orders: partial load: 429 Too Many Requests after retries |

### Alternatives considered
| Hypothesis | Posterior | Why rejected |
|---|---|---|
| schema_change | 0.1% | No schema version change on ['raw.orders', 'src.orders_api'] between 2026-12-22T00:00:00Z and 2026-12-22T13:00:00Z |
| job_failure_resource | 0.1% | All 8 recent runs of ingest_orders completed (no execution failure) |
| cloud_quota | 0.1% | All tracked cloud quotas below 98% of limit around onset |
| auth_failure | 0.0% | No 401/403/credential errors in ingest_orders logs since onset |

## 3. Timeline
| Time (UTC) | Kind | Event |
|---|---|---|
| 2026-12-22T11:32:00Z | config | configs/ingest_orders.json max_concurrency: 4 -> 64 (priya.n) |
| 2026-12-22T12:00:00Z | anomaly | mart.fct_revenue.row_count down 0.24x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 3482 vs baseline 1.463e+04, max/z/=7.4) |
| 2026-12-22T12:00:00Z | anomaly | raw.orders.row_count down 0.25x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 4055 vs baseline 1.617e+04, max/z/=7.3) |
| 2026-12-22T12:00:00Z | anomaly | src.orders_api.api_error_rate up 271.32x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 0.5562 vs baseline 0.00205, max/z/=11.8) |
| 2026-12-22T12:00:00Z | anomaly | src.orders_api.api_latency_ms up 3.08x baseline since 2026-12-22T12:00:00Z (5h, intermittent; latest 480.5 vs baseline 205.9, max/z/=5.8) |
| 2026-12-22T12:00:00Z | anomaly | stg.orders.row_count down 0.26x baseline since 2026-12-22T12:00:00Z (6h, ongoing; latest 4161 vs baseline 1.579e+04, max/z/=7.4) |
| 2026-12-22T12:05:00Z | job_failure | ingest_orders first PARTIAL: partial load: 429 Too Many Requests after retries |
| 2026-12-22T15:12:00Z | alert | ALRT-93335 fired on mart.fct_revenue.row_count |

## 4. Recommended actions (for humans; the agent changes nothing)
- Lower concurrency / add token-bucket limiter
- Re-pull missing pages
- Negotiate quota with provider

**Similar past incidents:** INC-130 Vendor API throttled (429) after concurrency increase

## 5. Read-only audit
- 99 tool calls, **0 writes**, blocked attempts: 0
- Platform fingerprint before `ea8a81d8933e9d0d` / after `ea8a81d8933e9d0d`: **UNCHANGED**
- Citation check: 5 cited evidence items, all resolved to real tool calls: True
