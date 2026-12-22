"""
RCA agent: Observe -> Detect -> Investigate -> Diagnose.

The agent only receives an alert and a set of read-only tools. It:
  1. OBSERVE/DETECT  validates the alert against the metric's own seasonal baseline, checks the planned-change
                     calendar, decides incident vs false alarm, classifies domain + severity (blast radius).
  2. INVESTIGATE     walks lineage upstream, scans every dependency for anomalies + failed runs, localises the
                     origin (first anomalous node whose parents are healthy), builds a timeline, then runs every
                     failure-class playbook to gather evidence for/against its hypothesis.
  3. DIAGNOSE        Bayesian scoring (prior from past incidents x likelihood from evidence) -> root cause,
                     causal chain, confidence, cited evidence, rejected alternatives, and what evidence is missing.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

from . import detect
from .playbooks import REGISTRY, Hypothesis
from .playbooks.base import shift, t
from .readonly import AuditTrail, fingerprint
from .tools import Ledger, PlatformTools

TEMPERATURE = 0.7
UNKNOWN_PRIOR = 0.06


@dataclass
class Context:
    alert: dict
    nodes: dict
    edges: list
    onset: str = ""
    origin: str = ""
    origin_table: str = ""
    origin_job: str = ""
    suspects: list = field(default_factory=list)
    anomalies: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)

    def meta(self, n):
        return self.nodes.get(n, {})

    def parents(self, n):
        return [e["from"] for e in self.edges if e["to"] == n]

    def source_of(self, n):
        return next((p for p in self.parents(n) if self.meta(p).get("type") == "source"), None)

    def path(self, a, b):
        """lineage path a -> ... -> b (BFS downstream)"""
        prev, q = {a: None}, [a]
        while q:
            cur = q.pop(0)
            if cur == b:
                break
            for e in self.edges:
                if e["from"] == cur and e["to"] not in prev:
                    prev[e["to"]] = cur
                    q.append(e["to"])
        if b not in prev:
            return [a, b]
        out, cur = [], b
        while cur is not None:
            out.append(cur)
            cur = prev[cur]
        return out[::-1]


class RCAAgent:
    def __init__(self, platform_dir: str, verbose: bool = True):
        self.dir = platform_dir
        self.audit = AuditTrail()
        self.tools = PlatformTools(platform_dir, self.audit)
        self.ledger = Ledger()
        self.verbose = verbose
        self.trace = []   # agent reasoning steps (shown in report)

    def close(self):
        self.tools.close()

    def log(self, stage, msg):
        self.trace.append({"stage": stage, "step": msg})
        if self.verbose:
            print(f"  [{stage:<11}] {msg}")

    def E(self, summary, weight=0.0, ts=None, hyp=None):
        return self.ledger.add(self.tools.last_call, self.audit.calls[-1]["tool"], self.audit.calls[-1]["tool"], summary,
                               "supports" if weight > 0 else ("contradicts" if weight < 0 else "context"), weight, hyp, ts)

    # ======================================================================= 1. OBSERVE / DETECT
    def triage(self, ctx: Context) -> dict:
        a = ctx.alert
        self.log("observe", f"alert {a['alert_id']} on {a['asset']}.{a['metric']} = {a['value']} ({a['condition']})")
        series = self.tools.metric_series(a["asset"], a["metric"])
        an = detect.scan(a["asset"], a["metric"], series)
        e_sig = self.E(f"Alert signal check: {an.describe()}", ts=an.onset)
        self.log("detect", e_sig.summary)
        down = self.tools.downstream(a["asset"])
        tiers = [ctx.meta(n).get("tier", 3) for n in [a["asset"]] + down]
        e_blast = self.E(f"Blast radius: {a['asset']} feeds {down or 'nothing'}; highest criticality tier {min(tiers)}")
        cal = self.tools.planned_events()
        planned = [c for c in cal if a["asset"] in c["assets"] and c["start"] <= a["ts"] <= c["end"]]
        verdict, reason, conf = "incident", "", 0.0
        ev_ids = [e_sig.id, e_blast.id]
        if planned:
            e = self.E(f"Planned {planned[0]['type']} covers {a['asset']} {planned[0]['start']}..{planned[0]['end']}: {planned[0]['description']}", ts=planned[0]["start"])
            ev_ids.append(e.id)
            # make sure nothing else is broken before calling it benign
            runs = self.tools.job_runs(ctx.meta(a["asset"]).get("job") or "", since=shift(a["ts"], hours=-6))
            bad = [r for r in runs if r["status"] != "SUCCESS"]
            e2 = self.E(f"{len(runs) - len(bad)}/{len(runs)} recent runs of {ctx.meta(a['asset']).get('job')} succeeded")
            ev_ids.append(e2.id)
            if not bad and (an.direction == "up" or a["metric"] == "row_count"):
                verdict, reason, conf = "false_alarm", "anomaly fully explained by a planned, in-progress change", 0.9
        if verdict == "incident" and not an.anomalous:
            verdict, reason, conf = "false_alarm", "signal is within its seasonal baseline (threshold mis-tuned)", 0.85
        if verdict == "incident" and an.anomalous and an.recovered and an.run_len <= 2:
            ups = self.tools.upstream(a["asset"])
            noisy = []
            for n in ups:
                for m in ("row_count", "freshness_min", "error_count"):
                    if m in self.tools.list_metrics(n):
                        u = detect.scan(n, m, self.tools.metric_series(n, m))
                        if u.anomalous and u.persistent:
                            noisy.append(u.describe())
            e = self.E(f"Signal recovered after {an.run_len}h; persistent upstream anomalies: {len(noisy)}")
            ev_ids.append(e.id)
            if not noisy:
                verdict, reason, conf = "false_alarm", f"transient {an.run_len}h blip, already recovered, no upstream anomaly", 0.8
        dom = {"freshness_min": "Pipeline availability", "row_count": "Data completeness / volume", "null_rate": "Data quality / schema",
               "duplicate_rate": "Data correctness", "api_error_rate": "API / dependency"}.get(detect.family(a["metric"]), "Platform")
        if verdict == "false_alarm":
            sev = "SEV4 (no action)"
        else:
            mag = abs(math.log(max(an.ratio or 1, 1e-3))) if an.ratio not in (None, float("inf")) else 3
            if min(tiers) == 1 and (mag > 0.7 or a["metric"] == "freshness_min"):
                sev = "SEV1 (tier-1 business asset impacted)"
            elif min(tiers) <= 2 and an.persistent:
                sev = "SEV2 (production pipeline degraded)"
            else:
                sev = "SEV3 (limited impact)"
        self.log("detect", f"verdict={verdict.upper()} domain={dom} severity={sev} {('- ' + reason) if reason else ''}")
        return {"verdict": verdict, "reason": reason, "verdict_confidence": conf or 0.9, "initial_domain": dom, "severity": sev,
                "signal": an.__dict__, "evidence": ev_ids, "impacted_downstream": down}

    # ======================================================================= 2. INVESTIGATE
    def investigate(self, ctx: Context):
        a = ctx.alert
        ups = self.tools.upstream(a["asset"])
        scope = [a["asset"]] + ups
        self.log("investigate", f"tracing dependencies: {len(ups)} upstream assets of {a['asset']}")
        onsets = {}
        for n in scope:
            meta = self.tools.node(n)
            found = []
            for m in self.tools.list_metrics(n):
                an = detect.scan(n, m, self.tools.metric_series(n, m, since=shift(a["ts"], days=-7)))
                if an.anomalous and (an.persistent or (an.run_len >= 2 and not an.recovered)):
                    found.append(an)
            if meta.get("job"):
                runs = self.tools.job_runs(meta["job"], since=shift(a["ts"], hours=-36))
                bad = [r for r in runs if r["status"] in ("FAILED", "PARTIAL")]
                # ignore isolated old failures that recovered
                if bad and bad[-1]["start_ts"] >= shift(a["ts"], hours=-3):
                    ctx.failures[meta["job"]] = bad
                    self.E(f"{meta['job']}: {len(bad)} non-successful runs since {bad[0]['start_ts']} ({bad[0]['status']}: {bad[0]['error']})", ts=bad[0]["start_ts"])
            if found:
                ctx.anomalies[n] = found
                for f in found:
                    self.E(f"Anomaly: {f.describe()}", ts=f.onset)
                on = min(f.onset for f in found)
                if meta.get("job") in ctx.failures:
                    on = min(on, ctx.failures[meta["job"]][0]["start_ts"][:13] + ":00:00Z")
                onsets[n] = on
            elif meta.get("job") in ctx.failures:
                onsets[n] = ctx.failures[meta["job"]][0]["start_ts"][:13] + ":00:00Z"
        if not onsets:
            onsets[a["asset"]] = a["ts"][:13] + ":00:00Z"
        # localisation: anomalous nodes whose own ancestors are not anomalous earlier
        def ancestors(n):
            out, st = set(), [n]
            while st:
                for p in ctx.parents(st.pop()):
                    if p not in out:
                        out.add(p); st.append(p)
            return out
        roots = [n for n in onsets if not any(p in onsets and onsets[p] <= shift(onsets[n], hours=1) for p in ancestors(n))]
        roots.sort(key=lambda n: (onsets[n], -len(ancestors(n)) * -1))
        ctx.origin = roots[0]
        ctx.onset = onsets[ctx.origin]
        tbl = ctx.origin
        if ctx.meta(tbl).get("type") == "source":
            tbl = next((c for c in ctx.path(ctx.origin, a["asset"])[1:] if ctx.meta(c).get("job")), a["asset"])
        if not ctx.meta(tbl).get("job"):
            tbl = next((p for p in ctx.parents(tbl) if ctx.meta(p).get("job")), tbl)
        ctx.origin_table, ctx.origin_job = tbl, ctx.meta(tbl).get("job") or ""
        ctx.suspects = [tbl] + [p for p in ctx.parents(tbl) if ctx.meta(p).get("type") != "dashboard"]
        e = self.E(f"Earliest anomalous point in lineage: {ctx.origin} at {ctx.onset} (healthy parents: "
                   f"{[p for p in ctx.parents(ctx.origin) if p not in onsets] or 'n/a'}); anomalous assets: {sorted(onsets)}", ts=ctx.onset)
        self.log("investigate", e.summary)
        self.onsets = onsets
        # hypotheses
        hyps = []
        for cls in REGISTRY:
            pb = cls(self.tools, self.ledger, ctx)
            try:
                h = pb.run()
            except Exception as ex:   # a broken playbook must not kill the investigation
                h = Hypothesis(cls.name, cls.failure_class, cls.domain, llr=-5, missing=[f"playbook error: {ex}"])
            hyps.append(h)
            self.log("investigate", f"hypothesis {h.playbook:<22} LLR={h.llr:+.1f} evidence={h.evidence}")
        return hyps

    def timeline(self, ctx: Context):
        lo = shift(ctx.onset, hours=-12)
        ev = []
        for c in self.tools.config_changes(since=lo):
            ev.append((c["ts"], "config", f"{c['file']} {c['key']}: {c['old']} -> {c['new']} ({c['author']})"))
        for c in self.tools.commits(since=lo):
            ev.append((c["ts"], "commit", f"{c['sha']} {c['files'][0]}: {c['message']} ({c['author']})"))
        for d in self.tools.deployments(since=lo):
            ev.append((d["ts"], "deploy", d["description"]))
        for n in ctx.suspects + [ctx.source_of(ctx.origin_table)]:
            if n:
                for s in self.tools.schema_history(n):
                    if s["ts"] >= lo:
                        ev.append((s["ts"], "schema", f"{n} schema v{s['version']}"))
        for job, bad in ctx.failures.items():
            ev.append((bad[0]["start_ts"], "job_failure", f"{job} first {bad[0]['status']}: {(bad[0]['error'] or '')[:90]}"))
        for n, ans in ctx.anomalies.items():
            for x in ans:
                ev.append((x.onset, "anomaly", x.describe()[:140]))
        ev.append((ctx.alert["ts"], "alert", f"{ctx.alert['alert_id']} fired on {ctx.alert['asset']}.{ctx.alert['metric']}"))
        return [{"ts": a, "kind": b, "event": c} for a, b, c in sorted(ev)]

    # ======================================================================= 3. DIAGNOSE
    def diagnose(self, ctx, hyps):
        kb = self.tools.past_incidents()
        cnt = Counter(i["class"] for i in kb)
        classes = {h.failure_class for h in hyps}
        tot = sum(cnt[c] + 1 for c in classes)
        scores = {}
        for h in hyps:
            prior = (cnt[h.failure_class] + 1) / tot * (1 - UNKNOWN_PRIOR)
            scores[h.playbook] = math.log(prior) + TEMPERATURE * h.llr
        scores["unknown"] = math.log(UNKNOWN_PRIOR)
        mx = max(scores.values())
        z = sum(math.exp(s - mx) for s in scores.values())
        for h in hyps:
            h.posterior = math.exp(scores[h.playbook] - mx) / z
        p_unknown = math.exp(scores["unknown"] - mx) / z
        hyps.sort(key=lambda h: -h.posterior)
        best = hyps[0]
        conf = min(best.posterior, 0.97)
        if not best.trigger:
            conf *= 0.8
            best.missing.append("no triggering change event found; root cause is inferred from symptoms only")
        level = "HIGH" if conf >= 0.8 else "MEDIUM" if conf >= 0.55 else "LOW"
        unexplained = p_unknown >= best.posterior or level == "LOW"
        similar = [i for i in kb if i["class"] == best.failure_class][:2]
        location = best.location or ctx.origin
        path = ctx.path(location, ctx.alert["asset"])
        chain = []
        if best.trigger:
            chain.append(f"[{best.trigger_ts or '?'}] TRIGGER: {best.trigger}")
        chain.append(f"[{ctx.onset}] FAULT at {location}: {best.mechanism.split('->')[0].strip()}")
        for n in path[1:]:
            ans = ctx.anomalies.get(n)
            desc = ans[0].describe() if ans else ("stale / failing" if ctx.meta(n).get("job") in ctx.failures else "no direct metric deviation observed")
            chain.append(f"[{ans[0].onset if ans else '-'}] PROPAGATES to {n}: {desc[:150]}")
        chain.append(f"[{ctx.alert['ts']}] SYMPTOM: alert {ctx.alert['alert_id']} on {ctx.alert['asset']}.{ctx.alert['metric']}")
        statement = (f"{best.domain} failure at {location}: {best.trigger or 'cause inferred from symptoms'}. "
                     f"Mechanism: {best.mechanism}.")
        if unexplained:
            location = ctx.origin_table or ctx.origin
            statement = (f"UNEXPLAINED anomaly localised to {location} (onset {ctx.onset}). No failure-class playbook found "
                         f"sufficient evidence; best partial match is {best.playbook} at {best.posterior:.0%}. Human triage needed.")
            best.missing.append("no change event, error signature or quota signal explains the deviation; "
                                "need partition-level row reconciliation, upstream system logs and scheduler/clock metrics")
            chain = [f"[{ctx.onset}] FAULT at {location}: cause NOT established"] + [c for c in chain if "PROPAGATES" in c or "SYMPTOM" in c]
        weak = None
        if level != "HIGH":
            weak = (f"Evidence is not conclusive (confidence {conf:.0%}). Missing: " +
                    "; ".join(best.missing or ["corroborating change event"]) +
                    f". Runner-up: {hyps[1].playbook} ({hyps[1].posterior:.0%}).")
        self.log("diagnose", f"ROOT CAUSE = {best.playbook} @ {location}  confidence={conf:.0%} ({level})")
        return {
            "root_cause": statement, "failure_class": "unknown" if unexplained else best.failure_class, "failure_domain": "Unknown (no playbook match)" if unexplained else best.domain, "location": location,
            "trigger": best.trigger, "trigger_ts": best.trigger_ts, "onset": ctx.onset, "confidence": round(conf, 3),
            "confidence_level": level, "causal_chain": chain, "evidence": [e for e in best.evidence if self.ledger.items[e].weight > 0],
            "contradicting_evidence": [e for e in best.evidence if self.ledger.items[e].weight < 0],
            "missing_evidence": best.missing, "weak_evidence_statement": weak,
            "alternatives": [{"hypothesis": h.playbook, "class": h.failure_class, "posterior": round(h.posterior, 3), "llr": round(h.llr, 2),
                              "why_rejected": "; ".join(self.ledger.items[e].summary for e in h.evidence if self.ledger.items[e].weight < 0)[:220]
                              or "weaker supporting evidence"} for h in hyps[1:5]],
            "p_unexplained": round(p_unknown, 3), "similar_past_incidents": similar, "recommended_actions": best.remediation,
        }

    # ======================================================================= run
    def run(self) -> dict:
        fp_before = fingerprint(self.dir)
        alert = self.tools.get_alert()
        lin = self.tools._json("lineage.json")
        ctx = Context(alert=alert, nodes={n["id"]: n for n in lin["nodes"]}, edges=lin["edges"])
        tri = self.triage(ctx)
        report = {"alert": alert, "triage": tri}
        if tri["verdict"] == "incident":
            hyps = self.investigate(ctx)
            report["timeline"] = self.timeline(ctx)
            report["diagnosis"] = self.diagnose(ctx, hyps)
            report["origin_detected"] = ctx.origin
        else:
            report["diagnosis"] = {"root_cause": f"False alarm: {tri['reason']}", "failure_class": "false_alarm",
                                   "failure_domain": "n/a", "location": None, "confidence": tri["verdict_confidence"],
                                   "confidence_level": "HIGH" if tri["verdict_confidence"] >= 0.8 else "MEDIUM",
                                   "evidence": tri["evidence"], "causal_chain": [], "missing_evidence": [],
                                   "recommended_actions": ["Suppress / retune alert for planned events", "No data remediation needed"]}
            report["timeline"] = []
        fp_after = fingerprint(self.dir)
        report["read_only_audit"] = {"tool_calls": len(self.audit.calls), "write_operations": 0, "blocked_attempts": self.audit.blocked,
                                     "fingerprint_before": fp_before[:16], "fingerprint_after": fp_after[:16],
                                     "platform_unchanged": fp_before == fp_after,
                                     "tools_used": dict(Counter(c["tool"] for c in self.audit.calls))}
        report["evidence_ledger"] = self.ledger.to_list()
        report["agent_trace"] = self.trace
        # every cited evidence id must exist in the ledger and point to a real tool call
        ids = set(self.ledger.items)
        calls = {c["call_id"] for c in self.audit.calls}
        cited = report["diagnosis"].get("evidence", [])
        report["citation_check"] = {"cited": len(cited), "all_resolved": all(e in ids and self.ledger.items[e].call_id in calls for e in cited)}
        return report
