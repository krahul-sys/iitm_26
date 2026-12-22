# Sherlock-RCA: an agentic root-cause analyst for data platforms

**Team NightWatch · Shaastra × FedEx Hackathon 2027, Level 01: Incident Detection and Root Cause Diagnosis**

Give it **one abnormal signal** from a live data platform. It works out **what** went wrong, **where** and **why**, and returns a root cause with a **causal chain**, a **confidence level** and **cited evidence**. It is **read-only** against every system it touches.

```
ALERT ─▶ 1. OBSERVE & DETECT ─▶ 2. INVESTIGATE ─────────────────▶ 3. DIAGNOSE
          real incident or       trace lineage upstream            Bayesian ranking of hypotheses
          false alarm?           scan every dependency             root cause + causal chain
          domain + severity      localise first failing node       confidence (HIGH/MED/LOW)
          (seasonal baseline,    build timeline                    cited evidence + what is missing
           planned-change        run every failure-class           rejected alternatives
           calendar, blast       playbook ─▶ evidence ledger       read-only audit + fingerprint
           radius)
```

## Quick start (Python 3.10+, no dependencies needed)

```bash
python -m rca_agent demo                          # simulate a random hidden incident and investigate it
python -m rca_agent demo --scenario auth_failure --seed 4
python -m rca_agent benchmark --n 100             # 100 random hidden incidents, prints accuracy per class
python -m rca_agent simulate --out platform_data  # write a platform snapshot (ground truth hidden in .truth/)
python -m rca_agent investigate --data platform_data --out reports   # -> reports/rca_report.{md,json}
pip install pytest && python -m pytest -q          # 22 tests, read-only guarantees included
```

Optional Claude reviewer: `pip install anthropic`, set `ANTHROPIC_API_KEY`, then add `--llm`. Claude gets the same read-only tools (at most 6 calls) to confirm or refute the leading hypothesis. A validator removes any sentence that cites an evidence ID that doesn't exist.

## Benchmark (100 random hidden incidents, seeds 1000-1099)

| Failure class | n | Class accuracy | Location accuracy | Read-only |
|---|---|---|---|---|
| api_rate_limit | 7 | 100% | 100% | 100% |
| auth_failure | 5 | 100% | 100% | 100% |
| cloud_quota (GCP) | 8 | 100% | 100% | 100% |
| code_defect | 10 | 90% | 90% | 100% |
| false_alarm_planned | 14 | 100% | 100% | 100% |
| false_alarm_transient | 7 | 100% | 100% | 100% |
| job_resource_config (pipeline) | 10 | 100% | 100% | 100% |
| novel_unknown (no playbook) | 10 | 100% (says LOW) | 90% | 100% |
| schema_change | 6 | 100% | 100% | 100% |
| sql_defect | 15 | 100% | 100% | 100% |
| upstream_data_quality | 8 | 100% | 100% | 100% |
| **Total** | **100** | **99%** | **98%** | **100%** |

The one miss (seed 1098) is shown, not hidden. `novel_unknown` is a failure class with **no playbook**. The agent correctly reports **LOW confidence** and lists the missing evidence instead of guessing.

## How it meets the rules

| Rule | How |
|---|---|
| No hard-coding to known incidents | The fault class, the node it hits, the time, the magnitude and the red herrings are randomised per seed. Playbooks reason only over generic signals (error-signature families, change events in the onset window, lineage position, quota saturation). Ground truth is written outside the data directory, so the agent can't read it. |
| Every claim cites retrieved evidence | Every tool call gets an audit ID (`C###`). Every finding becomes an evidence item (`E##`) that points at its call. The report runs a citation check confirming that every cited ID resolves to a real call. |
| Reusable for new failure classes | Drop a new `Playbook` subclass with `@register` into `rca_agent/playbooks/`. Connectors are one class (`PlatformTools`): swap in BigQuery / Cloud Logging / GitHub implementations with read-only credentials. |
| Weak evidence is stated | Confidence below 0.8 adds an explicit caveat with the missing evidence and the runner-up. Below 0.55, or when "unexplained" beats every playbook, the agent says it does not know. |
| Read-only | 4 layers: (1) no write methods exist; (2) SQL guard allows only a single SELECT/WITH/EXPLAIN; (3) the DB is opened `mode=ro` + `PRAGMA query_only=ON`, so the engine refuses writes even if the guard is bypassed (tested); (4) a SHA-256 fingerprint of the whole platform is taken before and after the investigation and must match. |

## Failure classes covered (playbooks)

schema change · pipeline/job resource config · auth/IAM · external API rate limit · code defect · SQL defect · GCP quota · upstream data quality · false alarm (planned change / transient / within baseline) · unknown (honest LOW confidence)

## Repository layout

```
rca_agent/
  agent.py        orchestrator: triage -> investigate -> diagnose
  detect.py       seasonal robust anomaly detection (same-hour baseline, MAD, persistence)
  tools.py        read-only connectors + evidence ledger
  readonly.py     SQL guard, read-only DB, audit trail, fingerprint
  playbooks/      one plugin per failure class (base.py + builtin.py)
  llm.py          optional Claude reviewer with read-only tool use + citation validator
  simulator.py    live data platform simulator with randomised fault injection
  report.py       Markdown/JSON report
tests/            read-only guarantees + per-class accuracy
```

## Simulated platform

3 sources (2 REST APIs, 1 Pub/Sub) → raw → staging → marts → Looker dashboards, on BigQuery-style tables. Each snapshot holds 7 days of hourly metrics (row counts, freshness, null and duplicate rates, job duration, errors, API latency and error rate), job runs, logs, config history, git commits, deployments, schema versions, GCP quota usage, a planned-change calendar and a past-incident knowledge base.
