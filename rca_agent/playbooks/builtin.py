"""Built-in failure-class playbooks. Each one forms a hypothesis, runs its own read-only probes,
and scores the evidence it finds (+ supports / - contradicts). Missing data is recorded explicitly."""
from __future__ import annotations

import re

from .base import SIG, Playbook, register, shift

RESOURCE_KEYS = r"memory|mem_|cpu|executor|worker|machine|timeout|disk"
CRED_KEYS = r"credential|secret|token|key_ref|service_account|sa_|password|auth"
RATE_KEYS = r"concurren|parallel|qps|rate|page_size|batch|threads"


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


@register
class SchemaChange(Playbook):
    name, failure_class, domain = "schema_change", "schema", "Schema / data contract"

    def run(self):
        c, h = self.ctx, self.h
        lo, hi = self.window(12, 1)
        null_cols = {a.metric.split(".", 1)[1] for a in c.anomalies.get(c.origin_table, []) if a.metric.startswith("null_rate")}
        changed = False
        for node in c.suspects + [c.source_of(c.origin_table)]:
            if not node:
                continue
            hist = self.tools.schema_history(node)
            for prev, cur in zip(hist, hist[1:]):
                if lo <= cur["ts"] <= hi:
                    removed = sorted(set(prev["columns"]) - set(cur["columns"]))
                    added = sorted(set(cur["columns"]) - set(prev["columns"]))
                    changed = True
                    self.ev(f"{node} schema v{prev['version']}->v{cur['version']} at {cur['ts']}: removed {removed}, added {added}",
                            3.0, ts=cur["ts"])
                    if h.trigger is None or node.startswith("src"):
                        pass
                    if h.location is None or not node.startswith("src"):
                        h.location, h.trigger, h.trigger_ts = node, f"schema change on {node} (removed {removed}, added {added})", cur["ts"]
                    hit = null_cols & set(removed)
                    if hit:
                        self.ev(f"NULL spike on {c.origin_table} columns {sorted(hit)} matches columns removed upstream", 2.5)
        if not changed:
            self.ev(f"No schema version change on {c.suspects} between {lo} and {hi}", -2.5)
            h.missing.append("source-system change log (schema registry only covers warehouse + declared sources)")
        logs = self.errors(c.origin_job, "schema")
        if logs:
            self.ev(f"{len(logs)} schema-related log lines in {c.origin_job}, first: {logs[0][:140]}", 1.5, ts=logs[0][:20])
        h.mechanism = "upstream contract change -> column no longer mapped -> NULLs in key column -> joins downstream drop rows"
        h.remediation = ["Map renamed column / pin schema version in the ingest contract",
                         "Backfill affected partitions after fix", "Add schema-contract check that fails fast on column removal"]
        return h


@register
class ResourceConfig(Playbook):
    name, failure_class, domain = "job_failure_resource", "pipeline", "Pipeline / job execution"

    def run(self):
        c, h = self.ctx, self.h
        runs = self.tools.job_runs(c.origin_job, since=shift(c.onset, hours=-2))
        failed = [r for r in runs if r["status"] == "FAILED"]
        if failed:
            self.ev(f"{len(failed)}/{len(runs)} runs of {c.origin_job} FAILED since {failed[0]['start_ts']}: {failed[0]['error']}",
                    1.0, ts=failed[0]["start_ts"])
            if re.search(SIG["oom"], failed[0]["error"] or "", re.I):
                self.ev(f"Failure signature is memory exhaustion: {failed[0]['error'][:120]}", 2.0, ts=failed[0]["start_ts"])
            else:
                self.ev(f"Failure error is not resource-related: {(failed[0]['error'] or '')[:100]}", -1.5)
        else:
            self.ev(f"All {len(runs)} recent runs of {c.origin_job} completed (no execution failure)", -2.5)
        lo, hi = self.window(12, 1)
        for ch in self.tools.config_changes(since=lo, until=hi, job=c.origin_job):
            if re.search(RESOURCE_KEYS, ch["key"], re.I):
                o, n = _num(ch["old"]), _num(ch["new"])
                down = o is not None and n is not None and n < o
                self.ev(f"Config {ch['file']} {ch['key']}: {ch['old']} -> {ch['new']} by {ch['author']} at {ch['ts']} ({ch.get('ticket')})",
                        2.5 if down else 0.8, ts=ch["ts"])
                h.trigger, h.trigger_ts = f"{ch['key']} changed {ch['old']}->{ch['new']} ({ch.get('ticket')})", ch["ts"]
        oom = self.errors(c.origin_job, "oom")
        if oom:
            self.ev(f"{len(oom)} OOM log lines in {c.origin_job}; first: {oom[0][:120]}", 1.0, ts=oom[0][:20])
        if failed and not h.trigger:
            h.missing.append(f"no config/deploy change found for {c.origin_job}; need executor metrics (GC, container memory)")
        h.location = c.origin_table
        h.mechanism = "job cannot complete -> table not refreshed -> freshness SLA breach and zero rows propagate downstream"
        h.remediation = ["Revert the resource config change", "Re-run failed partitions", "Add capacity guardrail to config review"]
        return h


@register
class AuthFailure(Playbook):
    name, failure_class, domain = "auth_failure", "auth", "Authentication / IAM"

    def run(self):
        c, h = self.ctx, self.h
        logs = self.errors(c.origin_job, "auth")
        pre = self.tools.search_logs(c.origin_job, SIG["auth"], until=shift(c.onset, hours=-1))
        if logs:
            self.ev(f"{len(logs)} auth errors in {c.origin_job} since onset (vs {len(pre)} before); first: {logs[0][:120]}",
                    3.0 if len(pre) == 0 else 1.0, ts=logs[0][:20])
        else:
            self.ev(f"No 401/403/credential errors in {c.origin_job} logs since onset", -3.0)
        lo, hi = self.window(12, 1)
        for ch in self.tools.config_changes(since=lo, until=hi, job=c.origin_job):
            if re.search(CRED_KEYS, ch["key"], re.I):
                self.ev(f"Credential reference changed {ch['old']} -> {ch['new']} by {ch['author']} at {ch['ts']} ({ch.get('ticket')})", 2.0, ts=ch["ts"])
                h.trigger, h.trigger_ts = f"credential_ref rotated {ch['old']} -> {ch['new']}", ch["ts"]
        if logs and not h.trigger:
            h.missing.append("IAM / Secret Manager audit log (key expiry or revocation not visible in config history)")
        h.location = c.origin_table
        h.mechanism = "ingest job cannot authenticate -> no data extracted -> zero rows / stale tables downstream"
        h.remediation = ["Bind the job to a valid secret version / re-grant role", "Re-run missed windows",
                         "Alert on credential expiry ahead of time"]
        return h


@register
class ApiRateLimit(Playbook):
    name, failure_class, domain = "api_rate_limit", "api", "External API / dependency"

    def run(self):
        c, h = self.ctx, self.h
        src = c.source_of(c.origin_table)
        if src:
            for a in c.anomalies.get(src, []):
                if a.metric in ("api_error_rate", "api_latency_ms") and a.direction == "up":
                    self.tools.metric_series(src, a.metric, since=shift(c.onset, hours=-3))
                    self.ev(f"Source API degraded: {a.describe()}", 1.5, ts=a.onset)
        logs = self.errors(c.origin_job, "rate_limit")
        if logs:
            self.ev(f"{len(logs)} throttling responses in {c.origin_job} since onset; first: {logs[0][:110]}", 2.5, ts=logs[0][:20])
        else:
            self.ev(f"No 429 / throttling in {c.origin_job} logs since onset", -2.5)
        lo, hi = self.window(12, 1)
        for ch in self.tools.config_changes(since=lo, until=hi, job=c.origin_job):
            if re.search(RATE_KEYS, ch["key"], re.I):
                o, n = _num(ch["old"]), _num(ch["new"])
                self.ev(f"Client config {ch['key']}: {ch['old']} -> {ch['new']} at {ch['ts']} by {ch['author']} ({ch.get('ticket')})",
                        2.0 if (o and n and n > o) else 0.5, ts=ch["ts"])
                h.trigger, h.trigger_ts = f"{ch['key']} raised {ch['old']}->{ch['new']}", ch["ts"]
        runs = self.tools.job_runs(c.origin_job, since=shift(c.onset, hours=-1))
        partial = [r for r in runs if r["status"] == "PARTIAL"]
        if partial:
            self.ev(f"{len(partial)} PARTIAL loads of {c.origin_job}: {partial[0]['error']}", 0.8, ts=partial[0]["start_ts"])
        if logs and not h.trigger:
            h.missing.append("vendor-side quota / status page (throttling may be provider-initiated)")
        h.location = c.origin_table
        h.mechanism = "client exceeds provider rate limit -> requests rejected (429) -> partial extraction -> volume drop downstream"
        h.remediation = ["Lower concurrency / add token-bucket limiter", "Re-pull missing pages", "Negotiate quota with provider"]
        return h


class _CodeChange(Playbook):
    exts: tuple = ()

    def run(self):
        c, h = self.ctx, self.h
        lo, hi = self.window(24, 1)
        meta = c.meta(c.origin_table)
        code = meta.get("code")
        if not code or not code.endswith(self.exts):
            self.ev(f"{c.origin_table} is not built from {'/'.join(self.exts)} code ({code})", -3.0)
            h.location = c.origin_table
            return h
        commits = self.tools.commits(since=lo, until=hi, path=code)
        if commits:
            cm = commits[-1]
            self.ev(f"Commit {cm['sha']} by {cm['author']} at {cm['ts']} changed {code}: '{cm['message']}'", 2.5, ts=cm["ts"])
            diff = cm.get("diff", "")
            risky = re.findall(r"^[+-].*\b(WHERE|JOIN|merge|on=|GROUP BY|filter|status|DISTINCT)\b.*$", diff, re.I | re.M)
            if risky:
                self.ev(f"Diff alters row-selection logic: {' | '.join(l.strip() for l in diff.splitlines() if l.startswith(('+', '-')) and not l.startswith(('+++', '---')))[:200]}",
                        1.5, ts=cm["ts"])
            h.trigger, h.trigger_ts = f"commit {cm['sha']} '{cm['message']}' on {code}", cm["ts"]
            deps = self.tools.deployments(since=lo, service=c.origin_job)
            if deps:
                self.ev(f"Deployed {deps[-1]['version']} to {c.origin_job} at {deps[-1]['ts']}", 1.0, ts=deps[-1]["ts"])
            else:
                h.missing.append("deployment record for the commit (cannot confirm when it went live)")
        else:
            self.ev(f"No commits to {code} between {lo} and {hi}", -3.0)
        runs = self.tools.job_runs(c.origin_job, since=shift(c.onset, hours=-1))
        if runs and all(r["status"] == "SUCCESS" for r in runs):
            self.ev(f"{c.origin_job} runs succeed while output is wrong (silent logic defect pattern)", 0.8)
        for a in c.anomalies.get(c.origin_table, []):
            if self.symptom(a):
                self.ev(f"Symptom consistent with logic change: {a.describe()}", 1.0, ts=a.onset)
                break
        h.location = c.origin_table
        return h


@register
class CodeDefect(_CodeChange):
    name, failure_class, domain = "code_defect", "code", "Application / transform code"
    exts = (".py", ".scala", ".java", ".ts")

    def symptom(self, a):
        return (a.metric == "duplicate_rate" and a.direction == "up") or (a.metric == "row_count" and a.direction == "up")

    def run(self):
        h = super().run()
        h.mechanism = "code change alters join/aggregation semantics -> fan-out duplicates / wrong row counts -> downstream marts inflated"
        h.remediation = ["Revert the commit / restore composite join key", "Rebuild affected partitions", "Add uniqueness test on grain"]
        return h


@register
class SqlDefect(_CodeChange):
    name, failure_class, domain = "sql_defect", "sql", "SQL / transformation logic"
    exts = (".sql",)

    def symptom(self, a):
        return a.metric == "row_count"

    def run(self):
        h = super().run()
        h.mechanism = "SQL change alters filter/join predicate -> rows silently excluded or multiplied -> downstream volume anomaly"
        h.remediation = ["Revert SQL change", "Rebuild affected partitions", "Add row-count reconciliation test vs source"]
        return h


@register
class CloudQuota(Playbook):
    name, failure_class, domain = "cloud_quota", "gcp", "Cloud infrastructure (GCP quota/capacity)"

    def run(self):
        c, h = self.ctx, self.h
        q = self.tools.quota_usage(since=shift(c.onset, hours=-2))
        hot = [r for r in q if r["used"] >= 0.98 * r["quota_limit"]]
        if hot:
            res = sorted({r["resource"] for r in hot})
            self.ev(f"Quota saturated: {res} at {max(r['used'] for r in hot):.0f}/{hot[0]['quota_limit']:.0f} from {hot[0]['ts']}", 2.5, ts=hot[0]["ts"])
            h.trigger, h.trigger_ts = f"{res[0]} quota exhausted", hot[0]["ts"]
        else:
            self.ev("All tracked cloud quotas below 98% of limit around onset", -2.5)
        logs = self.errors(c.origin_job, "quota")
        if logs:
            self.ev(f"{len(logs)} quota errors in {c.origin_job}; first: {logs[0][:120]}", 2.0, ts=logs[0][:20])
        elif hot:
            self.ev(f"No quota errors in {c.origin_job} logs despite saturation", -1.0)
        if hot:
            h.missing.append("per-user/per-query slot attribution (which workload consumed the quota)")
        h.location = c.origin_table
        h.mechanism = "shared cloud quota exhausted -> warehouse jobs rejected -> tables not refreshed downstream"
        h.remediation = ["Isolate ETL in a dedicated reservation", "Kill/limit the runaway workload", "Re-run failed jobs"]
        return h


@register
class UpstreamDataQuality(Playbook):
    name, failure_class, domain = "upstream_data_quality", "data_quality", "Data quality (source data)"

    def run(self):
        c, h = self.ctx, self.h
        own = [a for a in c.anomalies.get(c.origin_table, []) if a.metric.startswith(("null_rate", "duplicate_rate"))]
        if own and c.source_of(c.origin_table):
            self.ev(f"Quality anomaly starts at the ingestion boundary: {own[0].describe()}", 2.0, ts=own[0].onset)
        elif own:
            self.ev(f"Quality anomaly at {c.origin_table}, which is not an ingestion table", 0.3, ts=own[0].onset)
        else:
            self.ev(f"No null/duplicate-rate anomaly on {c.origin_table}", -2.5)
        lo, hi = self.window(12, 1)
        changes = len(self.tools.config_changes(since=lo, until=hi, job=c.origin_job))
        code = c.meta(c.origin_table).get("code")
        commits = len(self.tools.commits(since=lo, until=hi, path=code)) if code else 0
        sch = [s for n in c.suspects for s in self.tools.schema_history(n) if lo <= s["ts"] <= hi and s["version"] > 1]
        if changes + commits + len(sch) == 0:
            self.ev(f"No internal change (config, code, schema) touched {c.origin_table} in window -> points to source data", 1.5)
        else:
            self.ev(f"Internal changes exist near onset (config={changes}, commits={commits}, schema={len(sch)})", -1.5)
        runs = self.tools.job_runs(c.origin_job, since=shift(c.onset, hours=-1))
        if any(r["status"] != "SUCCESS" for r in runs):
            self.ev(f"{c.origin_job} has failing runs (data-quality issues normally load successfully)", -1.5)
        dq = self.errors(c.origin_job, "dq")
        if dq:
            self.ev(f"{len(dq)} data-quality check failures; first: {dq[0][:110]}", 1.0, ts=dq[0][:20])
        src = c.source_of(c.origin_table)
        h.location = c.origin_table
        h.trigger = f"bad records delivered by {src or 'upstream'}"
        h.trigger_ts = own[0].onset if own else None
        h.missing.append("source-system logs / vendor confirmation of the bad records")
        h.mechanism = "source delivers invalid values (no internal change) -> NULL keys enter warehouse -> joins drop rows downstream"
        h.remediation = ["Quarantine bad records", "Raise ticket with source owner", "Add not-null contract at ingestion"]
        return h
