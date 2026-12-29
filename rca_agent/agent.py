"""The agent: observe and detect -> investigate -> diagnose -> recommend -> prepare the approval package -> stop.

It gets one alert and a set of read-only lookups. It decides for itself what to look at next: which assets to
trace, where trouble starts, which explanations to test and whether it knows enough to recommend a change.
It ends at the human approval gate. Nothing in this package can carry out what it recommends.
"""
from __future__ import annotations

import math
import re
from collections import Counter

from . import approval, detect, impact, leads, remedies
from .case import Case, Fault, Lineage
from .config import DIAGNOSE
from .connectors import Connector, connect
from .evidence import Ledger
from .playbooks import REGISTRY, Hypothesis
from .readonly import RuntimeGuard, fingerprint
from .timeutil import hour_of, shift
from .tools import BudgetExceeded, Toolbox
from .trace import Trace

DOMAINS = {"freshness_min": "Pipeline availability", "row_count": "Missing or extra data", "null_rate": "Data quality or schema",
           "duplicate_rate": "Data correctness", "api_error_rate": "API or dependency", "error_count": "Pipeline availability"}


class Agent:
    def __init__(self, source: Connector | str, as_of: str | None = None, on_event=None, echo: bool = False, reviewer=None, rework: dict | None = None):
        """as_of   pretend it is this time and ignore anything newer (default: the newest data there is)
        reviewer   optional language model that checks the diagnosis (see llm.py)
        rework     an engineer's request to look again, from `approval.rework_request`"""
        self.source = connect(source) if isinstance(source, str) else source
        self.trace = Trace(on_event, echo)
        self.tools = Toolbox(self.source, self.trace, as_of)
        self.ledger = Ledger(self.trace)
        self.reviewer = reviewer
        self.guard = RuntimeGuard()
        self.rework = rework
        self.errors: list[str] = []                            # playbooks that crashed; tests insist this stays empty

    def close(self):
        self.source.close()

    # ================================================================================= run
    def run(self) -> dict:
        """Investigate one alert and return the approval package. Status is always AWAITING_APPROVAL."""
        before = fingerprint(self.source.paths())
        with self.guard:                                       # from here on this thread can only read
            case = self.observe()
            triage = self.detect(case)
            self.look_around(case, triage)
            faults, elsewhere = [], []
            if triage["verdict"] == "incident":
                starts = self.investigate(case, triage)
                faults = self.work_out(case, starts)
                elsewhere = self.early_signs(case, starts)
            else:
                elsewhere = self.early_signs(case, [])
                self._stage("recommend", "4. Recommend")
                faults.append(remedies.for_false_alarm(case, triage, elsewhere))
            timeline = self.timeline(case, faults)
        proof = {"before": before, "after": fingerprint(self.source.paths())}
        self._stage("approve", "5. Prepare the approval package")
        package = approval.build(self, case, triage, faults, timeline, elsewhere, proof)
        self.trace.add("gate", "approve", "Package ready. Status: AWAITING HUMAN APPROVAL. The agent stops here; it has not changed anything and cannot.",
                       package=package["package_id"])
        return package

    def _stage(self, key, title):
        self.tools.stage = key
        self.trace.add("stage", key, title)

    def _think(self, text, **data):
        self.trace.add("thought", self.tools.stage, text, **data)

    # ================================================================================= 1. observe and detect
    def observe(self) -> Case:
        self._stage("detect", "1. Observe and detect")
        alert = self.tools.alert()[0]
        for k, v in {"alert_id": "ALERT", "value": None, "condition": "raised", "source": "monitor"}.items():
            alert.setdefault(k, v)
        self._think(f"Alert {alert['alert_id']} on {alert['asset']}.{alert['metric']}: {alert['condition']}. First question: is it real?")
        if not self.tools.as_of:
            series = self.tools.metric_series(alert["asset"], alert["metric"])
            self.tools.as_of = max(series[-1][0] if series else alert["ts"], alert["ts"])
        case = Case(alert, Lineage(self.tools.lineage()[0]), self.tools.as_of, self.tools, self.ledger, self.trace)
        if self.rework:
            case.look_back_h = self.rework.get("look_back_h")
            self._think(f"{self.rework['by']} sent the last package back: \"{self.rework['comment']}\". Looking again" +
                        (f", without assuming {', '.join(self.rework['rule_out']).replace('_', ' ')}" if self.rework.get("rule_out") else "") +
                        (f", and {case.look_back_h} hours back instead of {DIAGNOSE['change_window_before_h']}" if case.look_back_h else "") + ".")
        # Reading recent changes first also teaches the masker the names of people, so they are hidden everywhere else.
        recent = shift(case.as_of, hours=-48)
        self.tools.changes(since=recent), self.tools.commits(since=recent), self.tools.deployments(since=recent)
        return case

    def detect(self, case: Case, waited: int = 0) -> dict:
        a, line = case.alert, case.lineage
        rows = self.tools.metric_series(a["asset"], a["metric"], since=shift(case.as_of, days=-28))
        sig = detect.scan(a["asset"], a["metric"], rows)
        clue = self.ledger.add("detect", rows, f"Compared with the same hour on the same kind of day: {sig.describe()}", ts=sig.onset)
        detect.survey(case, [a["asset"], *line.ancestors(a["asset"])])
        others = sorted(n for n in case.anomalies if n != a["asset"] or len(case.anomalies[n]) > 1 or case.anomalies[n][0].metric != a["metric"])
        broken = sorted(case.failures)
        budding = [e for e in case.early_signs if e.asset != a["asset"]]       # one odd value upstream: may be the start of something
        clues = [clue.id]
        verdict, reason, sure = "incident", "", None

        events = self.tools.planned_events()
        planned = [e for e in events if a["asset"] in e.get("assets", []) and e["start"] <= a["ts"] <= e["end"]]
        if planned:
            e = planned[0]
            clues.append(self.ledger.add("detect", events, f"Planned work covers {a['asset']} from {e['start']} to {e['end']}: {e['description']}", ts=e["start"], quotes=[e["start"]]).id)
            fits = sig.direction == "up" if e["type"] == "backfill" else True
            if fits and not others and not broken and not budding:
                verdict, reason, sure = "false_alarm", f"the planned {e['type']} fully explains it, and nothing else is wrong", 0.92
            else:
                self._think(f"Planned work alone does not explain this: {'the value went ' + str(sig.direction) if not fits else 'there is trouble upstream too'}. Treating it as real.")
        if verdict == "incident" and not others and not broken:
            if (sig.fresh or budding) and waited < 2 and self.tools.next_value(a["asset"], a["metric"]):
                odd = budding[0].describe() if budding else "one odd value so far, and nothing else is wrong"
                self._think(f"Too early to tell: {odd}. Waiting for the next hourly value before deciding.")
                case.as_of = self.tools.as_of = shift(case.as_of, hours=1)
                case.anomalies.clear(), case.failures.clear(), case.onsets.clear(), case.seen.clear(), case.early_signs.clear()
                self.trace.add("thought", "detect", f"New data arrived for {hour_of(case.as_of)}. Checking again.", clock=case.as_of)
                return self.detect(case, waited + 1)
            if not sig.anomalous:
                verdict, reason, sure = "false_alarm", "the value is normal for this hour and this kind of day; the monitor compares with the wrong days", 0.92
            elif sig.recovered and sig.points <= 2:
                verdict, reason, sure = "false_alarm", f"a single dip or spike of {sig.points} hour{'s' if sig.points > 1 else ''} that recovered by itself, with nothing wrong upstream", 0.85

        severity, why = ("SEV4", "no action needed on the data") if verdict == "false_alarm" else self.severity(line, [a["asset"]], sig)
        domain = DOMAINS.get(detect.family(a["metric"]), "Platform")
        text = {"incident": "This is a REAL INCIDENT", "false_alarm": "This is a FALSE ALARM"}[verdict]
        self.trace.add("decision", "detect", f"{text}{': ' + reason if reason else ''}. Severity {severity} ({why}). First guess at the domain: {domain}.",
                       verdict=verdict, severity=severity)
        return {"verdict": verdict, "reason": reason, "confidence": sure, "severity": severity, "severity_reason": why, "domain": domain,
                "signal": sig.describe(), "onset": sig.onset, "feeds": line.descendants(a["asset"]), "evidence": clues, "waited_hours": waited, "alert_is_false": verdict == "false_alarm"}

    @staticmethod
    def severity(line: Lineage, assets: list[str], sig) -> tuple[str, str]:
        tiers = {m: line.meta(m).get("tier", 3) for n in assets for m in [n, *line.descendants(n)]}
        if min(tiers.values()) == 1 and (sig.ratio is None or sig.ratio < 0.5 or sig.ratio > 2):
            return "SEV1", f"a business-critical asset ({next(n for n, t in tiers.items() if t == 1)}) is badly affected"
        return ("SEV2", "a production pipeline is degraded") if min(tiers.values()) <= 2 else ("SEV3", "limited impact")

    def look_around(self, case: Case, triage: dict) -> None:
        """An alert shows one symptom, and it may fire for the wrong reason. Is anything else on the platform broken?"""
        line, known = case.lineage, {k[0] for k in case.seen}
        rest = [n for n in line.nodes if n not in known and line.is_(n, "table")]
        if not rest:
            return
        self._think("An alert shows one symptom. Before going on, a look at the rest of the platform, in case something else is broken too.")
        before = set(case.onsets)
        detect.survey(case, rest)
        new = line.in_order(set(case.onsets) - before)
        above = [n for n in dict.fromkeys(m for t in new for m in line.ancestors(t)) if n not in known and n not in rest]
        if above:
            detect.survey(case, above)
        if triage["verdict"] == "false_alarm" and new:
            first = max((a for n in new for a in case.anomalies.get(n, [])), key=lambda a: a.score, default=None)
            severity, why = self.severity(line, new, first) if first else ("SEV2", "a job is failing")
            triage.update(verdict="incident", severity=severity, severity_reason=why, reason=f"the alert itself is a false alarm ({triage['reason']}), but the agent found other trouble at {', '.join(new[:3])}")
            self.trace.add("decision", "detect", f"The alert is a FALSE ALARM, but something else is REALLY BROKEN: {first.describe() if first else new[0]}. Severity {severity} ({why}).", verdict="incident", severity=severity)

    # ================================================================================= 2. investigate
    def investigate(self, case: Case, triage: dict) -> list[Fault]:
        """Find where trouble starts: abnormal assets with nothing abnormal before them upstream."""
        self._stage("investigate", "2. Investigate")
        line, alerted = case.lineage, case.alert["asset"]
        up = line.ancestors(alerted)
        self._think(f"{alerted} depends on {len(up)} upstream assets. Looking for the first one that went wrong." if not triage["alert_is_false"] else "Looking for the place where this trouble starts.")
        for n in line.in_order(case.anomalies):
            for a in case.anomalies[n]:
                self.ledger.add("investigate", case.seen[n, a.metric], a.describe(), ts=a.onset, quotes=[a.onset])
        onsets = case.onsets or {alerted: hour_of(case.alert["ts"])}
        roots = [n for n in onsets if not any(p in onsets and onsets[p] <= shift(onsets[n], hours=1) for p in line.ancestors(n))]
        faults = []
        for n in sorted(roots, key=lambda n: (onsets[n], n)):
            table = n
            if line.is_(n, "source"):
                fed = [c for c in line.children(n) if line.meta(c).get("job")]
                table = next((c for c in fed if c in onsets), fed[0] if fed else n)
            elif not line.meta(n).get("job"):
                table = next((p for p in line.parents(n) if line.meta(p).get("job")), n)
            if table in [f.table for f in faults]:
                continue
            src = line.source_of(table)
            faults.append(Fault(n, table, line.meta(table).get("job") or "", onsets[n], src, [table, *line.parents(table)]))
        for n in line.in_order(case.anomalies):                  # a column that is suddenly empty, and none of these faults delivers that column
            for a in case.anomalies[n]:
                column = a.metric.partition("null_rate.")[2]
                near = [f.table for f in faults if f.table in (n, *line.ancestors(n))]
                if column and a.direction == "up" and line.meta(n).get("job") and n not in near and not any(f"null_rate.{column}" in self.tools.metric_names(t) for t in near):
                    faults.append(Fault(n, n, line.meta(n)["job"], a.onset, line.source_of(n), [n, *line.parents(n)]))
                    break
        for f in faults:
            f.behind_alert = not triage["alert_is_false"] and (f.table == alerted or f.table in up or alerted in line.descendants(f.table))
        faults.sort(key=lambda f: (not f.behind_alert, f.onset, f.table))
        healthy = {f.table: [p for p in line.parents(f.origin) if p not in onsets] for f in faults}
        rows = [case.seen[k] for k in case.seen if k[0] in onsets][:3] or [self.tools.lineage()]
        for f in faults:
            self.ledger.add("investigate", rows, f"Trouble starts at {f.origin} at {f.onset}" + (f"; what feeds it ({', '.join(healthy[f.table])}) is healthy" if healthy[f.table] else ""), ts=f.onset)
        if len(faults) > 1:
            self._think(f"Trouble starts in {len(faults)} independent places: {', '.join(f.origin for f in faults)}. Working out each one separately.")
        else:
            self._think(f"The first thing to go wrong was {faults[0].origin}, at {faults[0].onset}. Everything else follows from it.")
        apart = [f.origin for f in faults if not f.behind_alert]
        if apart and not triage["alert_is_false"]:
            self._think(f"{', '.join(apart)} did not cause this alert, but {'needs' if len(apart) == 1 else 'need'} fixing too.")
        return faults[:4]

    def work_out(self, case: Case, starts: list[Fault]) -> list[dict]:
        """Test every explanation for every fault, then diagnose each one and recommend what to do about it."""
        cases = [(f"F{i}", fault, self.test_explanations(case, fault, f"F{i}")) for i, fault in enumerate(starts, 1)]
        self._stage("diagnose", "3. Diagnose")
        judged = []
        for fid, fault, found in cases:
            diagnosis, best = self.diagnose(case, fault, found, fid)
            if self.reviewer:
                self.reviewer.review(self, case, fault, diagnosis, found, fid)
            judged.append((fid, fault, diagnosis, best))
        self._stage("recommend", "4. Recommend")
        out = []
        for fid, fault, diagnosis, best in judged:
            harm = impact.assess(case, fault, diagnosis)
            out.append({"fault_id": fid, "diagnosis": diagnosis, "impact": harm, "recommendation": remedies.recommend(case, fault, diagnosis, best, harm, fid)})
        return out

    def test_explanations(self, case: Case, fault: Fault, fid: str) -> list[Hypothesis]:
        self._think(f"Testing {len(REGISTRY)} possible explanations for {fault.table}.", fault=fid)
        found = []
        for cls in REGISTRY:
            pb = cls(case, fault)
            try:
                h = pb.run()
            except BudgetExceeded:
                h = pb.h
                h.missing.append("the investigation budget ran out before every check was done")
            except Exception as e:                                      # one broken playbook must not stop the investigation
                self.errors.append(f"{cls.name}: {type(e).__name__}: {e}")
                h = Hypothesis(cls.name, cls.failure_class, cls.label, fault.table, missing=[f"playbook error: {type(e).__name__}: {e}"])
            if self.rework and cls.name in self.rework.get("rule_out", []):
                h.clues.append(self.ledger.add("investigate", self.tools.alert(), f"{self.rework['by']} ruled this out: \"{self.rework['comment']}\"", -12.0, cls.name, system="engineer"))
            found.append(h)
            self.trace.add("hypothesis", "investigate", f"{h.playbook.replace('_', ' ')}: score {h.score:+.1f} from {len(h.supporting)} clues for and {len(h.against)} against",
                           name=h.playbook, score=round(h.score, 2), fault=fid)
        return found

    # ================================================================================= 3. diagnose
    def diagnose(self, case: Case, fault: Fault, found: list[Hypothesis], fid: str):
        cfg = DIAGNOSE
        history = Counter(i["class"] for i in self.tools.past_incidents() if i.get("confirmed", True))
        per_class = Counter(h.failure_class for h in found)
        weight = {c: min(history[c] + 1, cfg["prior_ratio_cap"]) for c in per_class}
        total = sum(weight.values())
        logs = {id(h): math.log((1 - cfg["unexplained_prior"]) * weight[h.failure_class] / total / per_class[h.failure_class]) + cfg["temperature"] * h.score for h in found}
        unknown = math.log(cfg["unexplained_prior"])
        top = max(*logs.values(), unknown)
        z = sum(math.exp(v - top) for v in logs.values()) + math.exp(unknown - top)
        for h in found:
            h.probability = math.exp(logs[id(h)] - top) / z
        p_unknown = math.exp(unknown - top) / z
        found.sort(key=lambda h: -h.probability)
        best, runner_up = found[0], found[1]

        conf, limits = min(best.probability, cfg["max_confidence"]), []

        def cap(value, why):
            nonlocal conf
            if conf > value:
                conf = value
                limits.append(why)
        if len(best.systems) < 2:
            cap(cfg["single_system_cap"], "all clues come from a single system")
        if not any(e.specific for e in best.supporting):
            cap(cfg["medium"] - 0.01, "there are only general symptoms, nothing that points to this cause in particular")
        if not best.trigger_ts:
            cap(cfg["no_trigger_cap"], "no record of what set it off was found")
        if self.tools.unavailable:
            conf -= cfg["missing_source_penalty"] * len(self.tools.unavailable)
            limits.append(f"could not read: {', '.join(self.tools.unavailable)}")
            best.missing += [f"{s} ({why})" for s, why in self.tools.unavailable.items() if not any(m.startswith(s) for m in best.missing)]
        conf = max(conf, 0.05)
        level = "HIGH" if conf >= cfg["high"] else "MEDIUM" if conf >= cfg["medium"] else "LOW"
        unexplained = level == "LOW" or p_unknown >= best.probability
        if unexplained:
            level, conf = "LOW", min(conf, cfg["medium"] - 0.01)
            best.missing += ["no change record, error message or used-up limit explains what happened", "a row-by-row comparison of the affected hours", "clock, time-zone and scheduler logs"]
        where = fault.table if unexplained else best.location or fault.table
        cause = (f"Not explained yet. Something at {where} went wrong at {fault.onset}, but no explanation has enough evidence behind it "
                 f"(closest: {best.playbook.replace('_', ' ')}). An engineer needs to look before anything is changed.") if unexplained else (
                 f"{best.trigger[0].upper() + best.trigger[1:] if best.trigger else best.label + ', trigger unknown'}. As a result, {best.mechanism}.")
        cites = [e.id for e in best.supporting]
        check = self.ledger.verify(cites, self.tools.audit)
        why = f"{len(best.supporting)} clues from {len(best.systems)} independent system{'s' if len(best.systems) != 1 else ''} ({', '.join(sorted(best.systems))})" if best.supporting else "no supporting clues"
        diagnosis = {
            "root_cause": cause, "behind_alert": fault.behind_alert, "failure_class": "unknown" if unexplained else best.failure_class, "label": "Unexplained" if unexplained else best.label,
            "playbook": None if unexplained else best.playbook, "location": where, "onset": fault.onset,
            "trigger": None if unexplained else best.trigger, "trigger_ts": None if unexplained else best.trigger_ts,
            "confidence": round(conf, 2), "confidence_level": level, "confidence_basis": why, "confidence_limits": limits,
            "causal_chain": self.chain(case, fault, best, where, unexplained),
            "evidence": cites, "contradicting_evidence": [e.id for e in best.against], "citation_check": check,
            "missing_evidence": best.missing,
            "alternatives": [{"explanation": h.playbook.replace("_", " "), "failure_class": h.failure_class, "probability": round(h.probability, 3),
                              "why_not": (h.against[0].text if h.against else "fewer and weaker clues"), "evidence": [e.id for e in h.against[:2]]} for h in (found if unexplained else found[1:])[:4]],
            "probability_unexplained": round(p_unknown, 3),
            "similar_incidents": [] if unexplained else [i["id"] + ": " + i["summary"] for i in self.tools.past_incidents() if i["class"] == best.failure_class and i.get("confirmed", True)][:2],
        }
        self.trace.add("decision", "diagnose", f"{'NOT EXPLAINED' if unexplained else 'ROOT CAUSE'}: {cause} Confidence {conf:.0%} ({level}): {why}.",
                       fault=fid, confidence=round(conf, 2), level=level, where=where, since=fault.onset, trigger=diagnosis["trigger"],
                       ranking=[{"name": h.playbook, "p": round(h.probability, 3)} for h in found[:5]] + [{"name": "unexplained", "p": round(p_unknown, 3)}])
        if unexplained:
            self._think(f"No playbook explains this, so a look at what is new in the log of {fault.job or fault.table}.", fault=fid)
            try:
                diagnosis["leads"] = leads.from_log(case, fault)
            except BudgetExceeded:
                diagnosis["leads"] = []
            if not diagnosis["leads"]:
                self._think("Nothing new there either.", fault=fid)
        else:
            self._think(f"The next best explanation was {runner_up.playbook.replace('_', ' ')} ({runner_up.probability:.1%}): "
                        f"{runner_up.against[0].text if runner_up.against else 'fewer clues'}.")
        return diagnosis, None if unexplained else best

    def chain(self, case, fault, best, where, unexplained) -> list[dict]:
        """From the trigger to the alert, one step at a time."""
        out, a = [], case.alert
        if unexplained:
            out.append({"step": "Fault", "ts": fault.onset, "text": f"{where} went wrong; the cause is not established"})
        else:
            if best.trigger:
                out.append({"step": "Trigger", "ts": best.trigger_ts or "time unknown", "text": best.trigger})
            out.append({"step": "Fault", "ts": fault.onset, "text": f"{where}: {best.mechanism}"})
        below = [n for n in case.lineage.in_order(case.lineage.descendants(where)) if n in case.anomalies][:3]
        for n in case.lineage.path(where, a["asset"])[0 if unexplained else 1:] if fault.behind_alert else below:
            found = case.anomalies.get(n)
            if found and not (unexplained and n == where):
                first = min(found, key=lambda x: (x.onset, x.metric != "row_count", -x.score))
                out.append({"step": "Spread", "ts": first.onset, "text": first.describe()})
        out.append({"step": "Alert", "ts": a["ts"], "text": f"{a['alert_id']} on {a['asset']}.{a['metric']}: {a['condition']}"} if fault.behind_alert else
                   {"step": "Found", "ts": case.as_of, "text": "No alert covers this. The agent found it while looking around."})
        return out

    # ================================================================================= around it
    def early_signs(self, case: Case, starts) -> list[str]:
        """Single odd values that the known faults do not explain. Too early to diagnose, too important to hide."""
        explained = {n for f in starts for n in [f.table, *case.lineage.descendants(f.table)]}
        first = [a for a in case.early_signs if a.asset not in explained and not any(b.asset in case.lineage.ancestors(a.asset) for b in case.early_signs)]
        notes = [f"A second problem may be starting: {a.describe()}. It is a single value so far; look again when the next one arrives" for a in first]
        for text in notes:
            self._think(text + ".")
        return notes

    def timeline(self, case: Case, faults) -> list[dict]:
        onsets = [f["diagnosis"]["onset"] for f in faults if f["diagnosis"].get("onset")]
        lo = shift(min(onsets), hours=-12) if onsets else shift(case.alert["ts"], hours=-6)
        out = [{"ts": case.alert["ts"], "kind": "alert", "text": f"{case.alert['alert_id']} fired on {case.alert['asset']}.{case.alert['metric']}"}]
        out += [{"ts": c["ts"], "kind": "change", "text": f"{c['file']}: {c['key']} {c['old']} -> {c['new']}"} for c in self.tools.changes(since=lo)]
        out += [{"ts": c["ts"], "kind": "commit", "text": f"{c['sha']} {c['message'].splitlines()[0]} ({', '.join(c['files'])})"} for c in self.tools.commits(since=lo)]
        out += [{"ts": d["ts"], "kind": "deploy", "text": d.get("description") or d["service"]} for d in self.tools.deployments(since=lo)]
        out += [{"ts": s["start"], "kind": "status page", "text": f"{s['provider']}: {s['summary']}"} for s in self.tools.status_feed(since=lo) if s["start"] >= lo]
        for f in faults:
            for asset in {f["diagnosis"].get("location")} - {None}:
                out += [{"ts": v["ts"], "kind": "schema", "text": f"{asset} schema version {v.get('version', '?')}"} for v in self.tools.schema_history(asset) if v["ts"] >= lo]
        out += [{"ts": bad[0]["start_ts"], "kind": "job", "text": f"{job}: first {bad[0]['status'].lower()} run"} for job, bad in case.failures.items()]
        out += [{"ts": a.onset, "kind": "signal", "text": a.describe()} for found in case.anomalies.values() for a in found]
        seen, unique = set(), []
        for e in sorted(out, key=lambda e: (e["ts"], e["kind"])):
            if (e["ts"], e["text"]) not in seen and re.match(r"\d{4}-", e["ts"]):
                seen.add((e["ts"], e["text"]))
                unique.append(e)
        return unique
