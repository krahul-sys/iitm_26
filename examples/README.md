# Examples

## Approval packages and reasoning traces

Written by the agent, not edited by hand. Each folder holds the approval package (`.json` for machines, `.md` for people) and the full reasoning trace. All are `AWAITING_APPROVAL`: the agent stops there.
The platforms are simulated. Each one also contains harmless changes that look suspicious and text that tries to give the agent instructions. The agent was not told what was broken.

| Incident | Kind of failure | What was really broken | What the agent said | Confidence | Lookups | Reasoning |
|---|---|---|---|---|---|---|
| [01-pipeline-memory-cut](incidents/01-pipeline-memory-cut/approval_package.md) | Data pipeline failure | `landing.driver_shifts`: mem_limit_gib 12 -> 3 on etl-driver_shifts-load | setting mem_limit_gib was cut from 12 to 3 | 97% | 139 | [trace](incidents/01-pipeline-memory-cut/reasoning_trace.md) |
| [02-schema-column-renamed](incidents/02-schema-column-renamed/approval_package.md) | Schema or data-contract change | `raw.shipment_events`: rename of shipment_id on raw.shipment_events | column shipment_id was replaced by shipment_no in raw.shipment_events | 97% | 120 | [trace](incidents/02-schema-column-renamed/reasoning_trace.md) |
| [03-sql-wrong-logic](incidents/03-sql-wrong-logic/approval_package.md) | SQL or transformation error | `clean.inventory`: commit 68a2e65 on src/clean/inventory.sql | commit 68a2e65 "perf: limit scan range" | 97% | 130 | [trace](incidents/03-sql-wrong-logic/reasoning_trace.md) |
| [04-cloud-quota-used-up](incidents/04-cloud-quota-used-up/approval_package.md) | GCP service degradation or misconfiguration | `mart.dim_customer_daily`: bigquery.slots quota exhausted | cloud quota bigquery.slots was used up | 77% | 110 | [trace](incidents/04-cloud-quota-used-up/reasoning_trace.md) |
| [05-access-key-rotated](incidents/05-access-key-rotated/approval_package.md) | Authentication and permissions | `raw.customs_entries`: credential_ref secrets/ingest_customs_entries/versions/3 -> secrets/ingest_customs_entries/versions/4 | credential of ingest_customs_entries was switched from version 3 to version 4 | 62% | 108 | [trace](incidents/05-access-key-rotated/reasoning_trace.md) |
| [06-network-rule-removed](incidents/06-network-rule-removed/approval_package.md) | Connectivity, infrastructure and configuration change | `bronze.inventory`: egress to inventory.partner.example removed | network rule egress.allow:inventory.partner.example was removed | 95% | 202 | [trace](incidents/06-network-rule-removed/reasoning_trace.md) |
| [07-api-rate-limit](incidents/07-api-rate-limit/approval_package.md) | API failure, rate limit or dependency | `bronze.customs_entries`: parallelism 6 -> 36 on customs_entries_ingestion_dag | setting parallelism was raised from 6 to 36 | 97% | 145 | [trace](incidents/07-api-rate-limit/reasoning_trace.md) |
| [08-source-sends-empty-values](incidents/08-source-sends-empty-values/approval_package.md) | Data quality | `bronze.customs_entries`: source sends empty duty_amount | source src.customs_entries sends records with empty duty_amount | 87% | 112 | [trace](incidents/08-source-sends-empty-values/reasoning_trace.md) |
| [09-code-library-upgrade](incidents/09-code-library-upgrade/approval_package.md) | Framework or application code defect | `int.invoices_with_routes`: commit 9201204 upgraded dateutil==3.0 | commit 9201204 "chore: upgrade libraries" | 97% | 125 | [trace](incidents/09-code-library-upgrade/reasoning_trace.md) |
| [10-false-alarm](incidents/10-false-alarm/approval_package.md) | No incident: planned work | nothing | false alarm | 92% | 158 | [trace](incidents/10-false-alarm/reasoning_trace.md) |
| [11-two-faults-at-once](incidents/11-two-faults-at-once/approval_package.md) | Two independent causes | `clean.package_scans`: commit a954d7b on src/clean/package_scans.py; `landing.delivery_attempts`: rename of result_code on landing.delivery_attempts | column result_code was replaced by result_code_v2 in landing.delivery_attempts; commit a954d7b "refactor: drop redundant step" | 97%, 97% | 147 | [trace](incidents/11-two-faults-at-once/reasoning_trace.md) |
| [12-not-explained](incidents/12-not-explained/approval_package.md) | A failure nobody wrote a playbook for | `clean.invoices`: clock skew (no playbook exists) | not explained, needs a person | 20% | 116 | [trace](incidents/12-not-explained/reasoning_trace.md) |

Re-create all of them with `python examples/record_runs.py`.

## More

- [own_data](own_data): the same agent on exports from other tools, connected with one `sources.json`. See [docs/BRING_YOUR_OWN_DATA.md](../docs/BRING_YOUR_OWN_DATA.md).
- [add_a_failure_class.py](add_a_failure_class.py): teaches the agent a new kind of failure in one file, without touching the package.
