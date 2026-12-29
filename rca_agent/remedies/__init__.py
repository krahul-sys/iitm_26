"""Turn a diagnosis into options an engineer can approve, reject or send back."""
from __future__ import annotations

import statistics

from ..detect import scan
from ..timeutil import parse, shift
from . import builtin  # noqa: F401  (registers the built-in remedies)
from .base import KINDS, Option, Remedy, handles, setting_patch  # noqa: F401


def recommend(case, fault, diagnosis, hypothesis, harm, fid) -> dict:
    kind = "unknown" if hypothesis is None or not hypothesis.trigger_ref else hypothesis.trigger_ref.get("kind", "unknown")
    remedy = KINDS.get(kind, KINDS["unknown"])(case, fault, diagnosis, hypothesis, harm)
    try:
        options = remedy.options()
    except Exception as e:                                       # a broken remedy must not cost us the diagnosis
        case.trace.add("thought", "recommend", f"The remedy for {kind} failed ({type(e).__name__}: {e}). Recommending a closer look instead.", fault=fid)
        remedy = KINDS["unknown"](case, fault, diagnosis, hypothesis, harm)
        options = remedy.options()
    for letter, o in zip("ABCDE", options):
        o.id = letter
    best = options[0]
    best.recommended = True
    why = remedy.reason()
    if diagnosis["confidence_level"] == "MEDIUM" and best.strategy != "investigate":
        why += f" Confidence is only {diagnosis['confidence']:.0%}, so do the one-hour trial run first and stop if it does not help."
    failing = [c for c in best.validation if c["when"] == "after" and c["passes_now"] is False]
    if failing:
        case.trace.add("thought", "recommend", (f"Ran the {len(failing)} checks for \"is it fixed?\" now. All of them fail, as they should while the incident is going on." if len(failing) > 1
                                                  else "Ran the check for \"is it fixed?\" now. It fails, as it should while the incident is going on."), fault=fid)
    case.trace.add("decision", "recommend", f"Recommended for {fid}: {best.title}. {best.summary}" + (f" Data right again in about {best.minutes} minutes; can be undone {best.undo}." if best.minutes else ""),
                   fault=fid, option=best.id)
    return {"recommended": best.id, "reason": why, "options": [o.public() for o in options]}


# ------------------------------------------------------------------------------------------------- false alarms
def for_false_alarm(case, triage, elsewhere) -> dict:
    """Nothing is broken. Recommend closing the alert, and a better rule so it does not fire again."""
    a, sig = case.alert, triage["signal"]
    rule, file = f"{a['asset']}.{a['metric']}", "monitoring/rules.json"
    planned = next((e for e in case.tools.planned_events() if a["asset"] in e.get("assets", []) and e["start"] <= a["ts"] <= e["end"]), None)
    rows = case.tools.metric_series(a["asset"], a["metric"], since=shift(case.as_of, days=-28))
    replay = None
    if planned:
        title, change = "Close the alert and mute it until the planned work ends", setting_patch(file, f"{rule}.mute_until", None, planned["end"])
        note = f"Only this rule, only until {planned['end']}."
    elif "wrong days" in triage["reason"]:
        title, change = "Close the alert and compare like with like", setting_patch(file, f"{rule}.baseline", "median of the last 7 days", "same hour on the same kind of day (weekday or weekend)")
        note, replay = "The rule compares quiet weekends with busy weekdays.", "season"
    else:
        title, change = "Close the alert and wait for a second bad value", setting_patch(file, f"{rule}.values_needed", 1, 2)
        note, replay = "The rule reacts to a single value.", "twice"
    checks, evidence = [], list(triage["evidence"])
    if replay and a["metric"] == "row_count" and len(rows) > 24 * 9:
        old, new, caught = _replay(rows, replay)
        ev = case.ledger.add("recommend", rows, f"Replayed on the last {(len(rows) - 24 * 8) // 24} days: the old rule would have fired in {old} hours, the new rule in {new}. "
                                                f"The new rule still catches a 50% drop in {caught:.0%} of hours").id
        evidence.append(ev)
        checks.append({"when": "before", "question": "Replay both rules on recent history", "pass_if": "fewer false alarms, and a 50% drop is still caught in at least 95% of hours", "sql": None,
                       "result_now": f"{old} → {new} alert hours; 50% drop caught in {caught:.0%} of hours", "passes_now": new <= old and caught >= 0.95, "evidence": ev, "spec": None})
    checks.append({"when": "after", "question": f"Has {rule} stayed quiet for normal data?", "pass_if": "no alert for normal values in the next 7 days", "sql": None, "result_now": None, "passes_now": None, "evidence": None, "spec": None})
    risk = {"risk": "A real problem is noticed later, or not at all, while the rule is muted or softer", "likelihood": "low", "impact": "medium",
            "mitigation": "Freshness and error alerts stay on" + (f"; the mute ends by itself on {planned['end']}" if planned else "; the replay shows real drops are still caught"), "evidence": evidence[-1]}
    main = Option(title, "tune alert", f"No data needs repair. {note}", changes=[{"where": file, "what": title.split(" and ", 1)[1].capitalize(), "patch": change}], impact=[f"Changes: one line in {file}.", f"Users: nobody notices. Only the on-call engineer gets fewer false alarms.", "Data: not touched."],
                  recovery=["None needed: the data is correct."], risks=[risk], validation=checks, rollback={"when": ["The rule misses a real incident"], "how": ["Restore the old line in the rule file"], "minutes": 5}, minutes=0, undo="in about 5 minutes, one line",
                  approver="On-call data engineer", evidence=evidence, target={"kind": "alert_rule", "rule": rule}, id="A", recommended=True)
    close = Option("Only close the alert", "tune alert", "Leave the rule as it is. It will fire again in the same situation.", impact=["Changes: none.", "Users: the on-call engineer will be woken up again by the same thing."], recovery=["None needed: the data is correct."],
                   risks=[{"risk": "People get used to false alarms and miss a real one", "likelihood": "medium", "impact": "high", "mitigation": "Come back to the rule this week", "evidence": None}],
                   validation=[checks[-1]], rollback={"when": ["New signs of trouble appear"], "how": ["Reopen the alert"], "minutes": 0}, undo="at once", approver="On-call data engineer", evidence=evidence, target={"kind": "close"}, id="B")
    case.trace.add("decision", "recommend", f"Recommended: {title}. No change to any data.", option="A")
    return {"fault_id": "F0", "diagnosis": {
        "root_cause": f"No incident: {triage['reason']}.", "failure_class": "false_alarm", "label": "False alarm", "playbook": None, "location": a["asset"], "onset": triage["onset"], "trigger": None, "trigger_ts": None,
        "confidence": triage["confidence"], "confidence_level": "HIGH", "confidence_basis": "the signal itself, the calendar, and a check of everything upstream and of the rest of the platform", "confidence_limits": [],
        "behind_alert": True, "causal_chain": [{"step": "Signal", "ts": triage["onset"] or a["ts"], "text": sig}, {"step": "Alert", "ts": a["ts"], "text": f"{a['alert_id']} on {rule}: {a['condition']}"}], "evidence": triage["evidence"],
        "contradicting_evidence": [], "citation_check": case.ledger.verify(triage["evidence"], case.tools.audit), "missing_evidence": [f"{s} ({w})" for s, w in case.tools.unavailable.items()], "alternatives": [],
        "probability_unexplained": 0, "similar_incidents": [i["id"] + ": " + i["summary"] for i in case.tools.past_incidents() if i["class"] == "false_alarm"][:2]},
        "impact": {"from": None, "to": None, "hours": 0, "tables": [], "dashboards": [], "owners": [], "if_nothing_is_done": "Nothing happens to the data. The same alert will fire again.", "recoverable": {"how": "none", "text": "No data is lost."}},
        "recommendation": {"recommended": "A", "reason": "It stops this false alarm from coming back and still catches real problems.", "options": [main.public(), close.public()]}, "elsewhere": elsewhere}


def _replay(rows, kind):
    """Hours in which the old and the new rule would have fired, and how often the new rule sees a 50% drop."""
    values, start, old, new, caught, total = dict(rows), 24 * 8, 0, 0, 0, 0
    stamps, previous_bad = [ts for ts, _ in rows], False
    for i, ts in enumerate(stamps):
        if i < start:
            continue
        week = [values.get(shift(ts, days=-d)) for d in range(1, 8)]
        week = statistics.median(v for v in week if v is not None) or 1
        alike = [values.get(shift(ts, days=-d)) for d in range(1, 28) if (parse(shift(ts, days=-d)).weekday() >= 5) == (parse(ts).weekday() >= 5)]
        alike = statistics.median([v for v in alike if v is not None] or [week]) or 1
        normal = alike if kind == "season" else week
        off = lambda v, n: v / n < 0.6 or v / n > 1.6                                                       # noqa: E731
        bad = off(values[ts], normal)
        old += off(values[ts], week)
        new += bad if kind == "season" else bad and previous_bad
        previous_bad = bad
        total += 1
        caught += off(values[ts] * 0.5, normal)
    return old, new, caught / max(1, total)


__all__ = ["recommend", "for_false_alarm", "scan"]
