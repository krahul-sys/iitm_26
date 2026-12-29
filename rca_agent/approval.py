"""The approval package and the human gate.

`build` turns an investigation into one package, sealed with a SHA-256 of its content. The agent's work ends
there, with the status AWAITING_APPROVAL. `decide` records what a person decided about exactly that package.
Recording is all it does. No function in this project carries out a recommendation, whatever was decided.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone

from . import config

KINDS = {"EMAIL": "email address(es)", "PERSON": "name(s) of people", "SECRET": "secret(s)", "TOKEN": "token(s)", "CARD": "card number(s)", "PHONE": "phone number(s)", "GOV_ID": "government id(s)",
         "IP": "IP address(es)", "ADDRESS": "address(es)", "BIRTH_DATE": "birth date(s)", "PRIVATE_KEY": "private key(s)"}
DECISIONS = ("approve", "reject", "send_back")
STATUS = {"approve": "APPROVED", "reject": "REJECTED", "send_back": "SENT_BACK"}


class GateError(ValueError):
    """The decision was not accepted. The message says why."""


# ------------------------------------------------------------------------------------------------ build
def build(agent, case, triage, faults, timeline, elsewhere, proof) -> dict:
    tools, a, rework = agent.tools, case.alert, agent.rework
    number = rework["number"] if rework else 1
    totals = tools.audit.totals()
    review = agent.reviewer.usage() if agent.reviewer else {"provider": None, "model": None, "calls": 0, "input_tokens": 0, "output_tokens": 0}
    cited = [i for f in faults for i in f["diagnosis"]["evidence"] + f["diagnosis"]["contradicting_evidence"]]
    cited += [r["evidence"] for f in faults for o in f["recommendation"]["options"] for r in o["risks"] if r.get("evidence")]
    cited += [c["evidence"] for f in faults for o in f["recommendation"]["options"] for c in o["validation"] if c.get("evidence")]
    cited += [i for f in faults for o in f["recommendation"]["options"] for i in o["evidence"]] + triage["evidence"]
    cited += [i for f in faults for x in f["diagnosis"].get("leads", []) for i in x["cites"] if i in agent.ledger.items]
    cited += [t["evidence"] for f in faults for t in f["impact"]["tables"] if t.get("evidence")] + [f["impact"]["recoverable"].get("evidence") for f in faults]
    cited = sorted({i for i in cited if i})
    package = {
        "schema_version": "1.0",
        "package_id": f"PKG-{a['alert_id']}-r{number}", "revision": number, "supersedes": rework["previous"]["package_id"] if rework else None,
        "status": "AWAITING_APPROVAL", "changes_applied": False,
        "prepared_by": {"agent": "Sherlock-RCA", "version": config.VERSION, "settings_hash": config.fingerprint(), "mode": "rules only" if not agent.reviewer else "rules + language model" if review["verdicts"] or review["leads"] else "rules only (the language model gave no usable answer)"},
        "headline": "", "summary": [],
        "incident": {"alert": a, "verdict": triage["verdict"], "verdict_reason": triage["reason"], "alert_is_false": triage["alert_is_false"], "severity": triage["severity"], "severity_reason": triage["severity_reason"],
                     "domain": triage["domain"], "signal": triage["signal"], "data_as_of": case.as_of, "waited_hours": triage["waited_hours"], "evidence": triage["evidence"]},
        "faults": [{k: v for k, v in f.items() if k != "elsewhere"} for f in faults],
        "also_noticed": elsewhere, "timeline": timeline,
        "evidence": [_evidence(agent, i) for i in cited],
        "approval": {"gate": "HUMAN", "allowed_decisions": list(DECISIONS), "approvers": sorted({o["approver"] for f in faults for o in f["recommendation"]["options"] if o["recommended"]}),
                     "note": "The agent stops here. It has no ability to carry out any option."},
        "safety": {"lookups": totals["tool_calls"], "writes": 0, "writes_blocked": len(agent.guard.blocked), "queries_refused": len(tools.audit.refused), "guarded_operations": agent.guard.checked,
                   "platform_unchanged": proof["before"] == proof["after"], "fingerprint_before": proof["before"][:16], "fingerprint_after": proof["after"][:16],
                   "masked_values": tools.masker.summary(), "instructions_found_in_data": tools.security, "sources_unavailable": tools.unavailable},
        "usage": {"tool_calls": totals["tool_calls"], "tool_calls_by_name": totals["by_tool"], "language_model": review},
    }
    package["citation_check"] = agent.ledger.verify(cited, tools.audit)
    package["headline"], package["summary"] = _words(package)
    if rework:
        package["rework"] = {"request": rework["comment"], "asked_by": rework.get("by"), "ruled_out": rework.get("rule_out", []), "what_changed": _differences(rework["previous"], package)}
    package["integrity"] = {"algorithm": "sha256", "content_hash": content_hash(package)}
    return package


def content_hash(package: dict) -> str:
    body = {k: v for k, v in package.items() if k != "integrity"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _evidence(agent, i) -> dict:
    e = agent.ledger.items[i]
    calls = [next(c for c in agent.tools.audit.calls if c["id"] == cid) for cid in e.calls]
    return {**{k: v for k, v in e.public().items() if k != "quotes"},
            "lookups": [{"id": c["id"], "tool": c["tool"], "args": c["args"], "rows": c["rows"], "sample": agent.tools.audit.samples[c["id"]][:4]} for c in calls[:3]]}


def _words(p) -> tuple[str, list[str]]:
    """Headline and three plain sentences for someone who has one minute."""
    a, inc = p["incident"]["alert"], p["incident"]
    if inc["verdict"] == "false_alarm":
        o = p["faults"][0]["recommendation"]["options"][0]
        return (f"False alarm on {a['asset']}", [f"The alert on {a['asset']}.{a['metric']} is a false alarm: {inc['verdict_reason']}.", f"Recommended: {o['title'][0].lower()}{o['title'][1:]}.",
                                                 "No data is wrong and nothing needs repair." + (f" Separately, this needs a look: {'; '.join(p['also_noticed'])}." if p["also_noticed"] else "")])
    first, several = p["faults"][0], len(p["faults"]) > 1
    behind, apart = [f for f in p["faults"] if f["diagnosis"]["behind_alert"]], [f for f in p["faults"] if not f["diagnosis"]["behind_alert"]]
    name = lambda f: f"({f['fault_id']}) at {f['diagnosis']['location']}, {f['diagnosis']['trigger'] or 'cause not established'}"                     # noqa: E731
    d, o, harm = first["diagnosis"], first["recommendation"]["options"][0], first["impact"]
    worst = next((t for t in sorted(harm["tables"], key=lambda t: (t.get("tier") or 9)) if t.get("rows_expected")), None)
    size = f"{worst['asset']} has {worst['share']:.0%} of its normal rows since {_clock(worst['since'])}" if worst and worst.get("share") is not None else (
        f"{a['asset']}.{a['metric']} is abnormal since {_clock(d['onset'])}" if d["behind_alert"] else f"{d['location']} is abnormal since {_clock(d['onset'])}")
    boards = f", and {', '.join(harm['dashboards'])} {'shows' if len(harm['dashboards']) == 1 else 'show'} wrong numbers" if harm["dashboards"] else ""
    if d["failure_class"] == "unknown":
        cause = f"The trouble starts at {d['location']}, but the evidence does not say why."
        if d.get("leads"):
            cause += f" There {'is 1 lead' if len(d['leads']) == 1 else 'are ' + str(len(d['leads'])) + ' leads'} to follow, not confirmed yet."
    elif len(behind) > 1 or (several and not behind):
        some = behind or apart
        cause = f"There are {len(some)} independent causes: " + "; ".join(map(name, some)) + f". {'Both' if len(some) == 2 else 'All'} have to be fixed."
    else:
        cause = f"The cause is at {d['location']}: {d['trigger'] or d['root_cause']} ({d['confidence']:.0%} confident)."
    if inc["alert_is_false"]:
        size = f"The alert on {a['asset']} is a false alarm, but the agent found real trouble elsewhere: {size[0].lower() + size[1:] if size.startswith('The ') else size}"
    elif behind and apart:
        cause += f" The agent also found trouble that did not cause this alert: {'; '.join(map(name, apart))}."
    act = "; ".join(f"{f['recommendation']['options'][0]['title']}" + (f" ({f['fault_id']})" if several else "") for f in p["faults"])
    longest = max(f["recommendation"]["options"][0]["minutes"] for f in p["faults"])
    return (f"{inc['severity']}: {d['label'] if d['failure_class'] != 'unknown' else 'Unexplained incident'} at {d['location']}",
            [f"{size}{boards}.", cause, f"Recommended: {act}." + (f" About {longest} minutes until the data is right again; it can be undone {o['undo']}." if longest else "") + " Nothing has been changed yet."])


def _clock(ts):
    return f"{ts[11:16]} UTC on {int(ts[8:10])} {_MONTHS[int(ts[5:7]) - 1]}"


def _differences(old, new) -> list[str]:
    d, o = new["faults"][0]["diagnosis"], new["faults"][0]["recommendation"]["options"][0]
    out = []
    for label, was, now in (("Root cause", old["root_cause"], d["root_cause"]), ("Confidence", f"{old['confidence']:.0%}", f"{d['confidence']:.0%}"), ("Recommendation", old["recommended"], o["title"])):
        out.append(f"{label}: unchanged ({now})" if was == now else f"{label}: was \"{was}\", now \"{now}\"")
    return out


# ------------------------------------------------------------------------------------------------ save and load
def save(package: dict, trace, out: str) -> str:
    """Write the package and the reasoning trace, both for machines and for people."""
    os.makedirs(out, exist_ok=True)
    for name, text in {"approval_package.json": json.dumps(package, indent=2, ensure_ascii=False), "approval_package.md": markdown(package),
                       "reasoning_trace.jsonl": trace.jsonl(), "reasoning_trace.md": trace.markdown(package["package_id"])}.items():
        with open(os.path.join(out, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    return out


def load(folder: str) -> dict:
    with open(os.path.join(folder, "approval_package.json"), encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------------------------------------ the gate
def decide(package: dict, decision: str, by: str, options: dict | None = None, comment: str = "", folder: str | None = None) -> dict:
    """Record a person's decision. Nothing is carried out: that is for people and their normal release process."""
    if decision not in DECISIONS:
        raise GateError(f"decision must be one of {', '.join(DECISIONS)}")
    if not by or not by.strip():
        raise GateError("a decision needs the name of the person who made it")
    if re.search(r"sherlock|\bagent\b|\bbot\b", by, re.I):
        raise GateError("the agent cannot approve its own work; a person has to decide")
    if content_hash(package) != package.get("integrity", {}).get("content_hash"):
        raise GateError("the package was changed after it was prepared, so it cannot be decided on; ask for a new one")
    if package["status"] != "AWAITING_APPROVAL":
        raise GateError(f"the package is {package['status']}, not awaiting approval")
    target = os.path.join(folder, "decision.json") if folder else None
    if target and os.path.exists(target):
        raise GateError("this package has already been decided on")
    chosen = {}
    if decision == "approve":
        for f in package["faults"]:
            pick = (options or {}).get(f["fault_id"]) or f["recommendation"]["recommended"]
            match = next((o for o in f["recommendation"]["options"] if o["id"] == pick), None)
            if not match:
                raise GateError(f"{f['fault_id']} has no option {pick}")
            chosen[f["fault_id"]] = {"option": pick, "title": match["title"]}
    elif not comment.strip():
        raise GateError("please say why, so the next person (or the agent) knows what to do differently")
    record = {"package_id": package["package_id"], "content_hash": package["integrity"]["content_hash"], "decision": decision, "status": STATUS[decision], "options": chosen,
              "decided_by": by.strip(), "comment": comment.strip(), "decided_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "carried_out": False,
              "note": {"approve": "Recorded. Nothing has been changed: hand the approved option to your normal release process.", "reject": "Recorded. The package is closed.",
                       "send_back": "Recorded. The agent can look again with your comment and prepare a new revision."}[decision]}
    if target:
        with open(target, "w", encoding="utf-8", newline="\n") as f:
            json.dump(record, f, indent=2, ensure_ascii=False)
    return record


def rework_request(package: dict, record: dict, rule_out=(), look_back_h: int | None = None) -> dict:
    """What the agent needs to look again after a package was sent back."""
    d, o = package["faults"][0]["diagnosis"], package["faults"][0]["recommendation"]["options"][0]
    return {"number": package["revision"] + 1, "comment": record["comment"], "by": record["decided_by"], "rule_out": list(rule_out), "look_back_h": look_back_h,
            "previous": {"package_id": package["package_id"], "root_cause": d["root_cause"], "confidence": d["confidence"], "recommended": o["title"]}}


# ------------------------------------------------------------------------------------------------ for people
def _cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _table(head, rows) -> list[str]:
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]


def markdown(p: dict) -> str:
    inc, a, s = p["incident"], p["incident"]["alert"], p["safety"]
    false_alarm = inc["verdict"] == "false_alarm"
    L = [f"# {p['headline']}", "", f"**Approval package {p['package_id']}**" + (f", replaces {p['supersedes']}" if p["supersedes"] else "") + ". All times are UTC.", "",
         "> **Status: AWAITING HUMAN APPROVAL.** Nothing has been changed. The agent has stopped and has no ability to carry out any of this.", "", " ".join(p["summary"]), ""]
    if p.get("rework"):
        L += ["## What changed since the last revision", "", f"{p['rework']['asked_by']} sent it back: \"{p['rework']['request']}\"", ""] + [f"- {x}" for x in p["rework"]["what_changed"]] + [""]
    first = p["faults"][0]
    L += ["## Decision needed", "", "Approve the recommended option, choose another one, reject the package, or send it back with a question.", ""]
    rows = []
    for f in p["faults"]:
        for o in f["recommendation"]["options"]:
            rows.append([f["fault_id"] if len(p["faults"]) > 1 else "", f"**{o['id']}. {o['title']}** (recommended)" if o["recommended"] else f"{o['id']}. {o['title']}",
                         f"about {o['minutes']} min" if o["minutes"] else "-", o["undo"] or "-", o["approver"]])
    head = ["Fault", "Option", "Time until the data is right", "Can it be undone?", "Who approves"]
    L += _table(head, rows) if len(p["faults"]) > 1 else _table(head[1:], [r[1:] for r in rows])
    L += [""] + [f"**Why option {f['recommendation']['recommended']}{' for ' + f['fault_id'] if len(p['faults']) > 1 else ''}:** {f['recommendation']['reason']}  " for f in p["faults"]]
    L += ["", "Times are estimates: the usual time for such a change, plus the normal run time of the jobs with 4 hours re-run side by side."] if any(r[2] != "-" for r in rows) else []
    L += ["", "## 1. What happened", "",
          f"- **Alert:** {a['alert_id']} on `{a['asset']}.{a['metric']}` at {a['ts']}: {a['condition']}", f"- **Verdict:** {'false alarm' if false_alarm else 'real incident'}" + (f": {inc['verdict_reason']}" if inc["verdict_reason"] else ""),
          f"- **Severity:** {inc['severity']}, because {inc['severity_reason']}" if not false_alarm else f"- **Severity:** {inc['severity']}, {inc['severity_reason']}", f"- **Data up to:** {inc['data_as_of']}", ""]
    for f in p["faults"]:
        d, i, r = f["diagnosis"], f["impact"], f["recommendation"]
        tag = f" ({f['fault_id']}: {d['location']})" if len(p["faults"]) > 1 else ""
        if i["tables"]:
            L += [f"### Impact{tag}", ""] + _table(["Table", "Since", "Rows recorded", "Rows expected", "Share", "Owner"], [
                [t["asset"], t["since"], f"{t['rows']:,}" if "rows" in t else "-", f"{t['rows_expected']:,}" if "rows_expected" in t else "-", f"{t['share']:.0%}" if t.get("share") is not None else t.get("note", "-"), t.get("owner") or "-"] for t in i["tables"]])
            L += ["", f"- **Dashboards with wrong numbers:** {', '.join(i['dashboards']) or 'none'}", f"- **If nobody acts:** {i['if_nothing_is_done']}", f"- **Can the data be recovered?** {i['recoverable']['text']}", ""]
        L += [f"## 2. {'Why it is a false alarm' if false_alarm else 'Why it happened'}{tag}", "", f"**{d['root_cause']}**", "", f"- **Kind of failure:** {d['label']}", f"- **Where:** `{d['location']}`" + (f", since {d['onset']}" if d["onset"] else ""),
              f"- **Confidence:** {d['confidence']:.0%} ({d['confidence_level']}), based on {d['confidence_basis']}" + (f". Held back because {'; '.join(d['confidence_limits'])}" if d["confidence_limits"] else ""), "", "### From cause to alert", ""]
        L += [f"{n}. **{c['step']}** ({c['ts']}): {c['text']}" for n, c in enumerate(d["causal_chain"], 1)]
        led = {e["id"]: e for e in p["evidence"]}
        if d["evidence"]:
            L += ["", "### Evidence", "", "Everything below was looked up by the agent. `C###` is the lookup it came from (see the reasoning trace). The weight says how strongly it speaks for this cause: +3 is very strong, +1 is mild.", ""]
            L += _table(["Evidence", "Lookup", "Source", "Weight", "What it shows"], [[e, ", ".join(led[e]["calls"]), led[e]["system"], f"{led[e]['weight']:+.1f}" if led[e]["weight"] else "", led[e]["text"]] for e in d["evidence"]])
        if d["contradicting_evidence"]:
            L += ["", "**Speaks against it:** " + "; ".join(f"{e} {led[e]['text']}" for e in d["contradicting_evidence"])]
        if d.get("leads"):
            L += ["", "### Leads to follow (not confirmed)", "", "Nothing we know explains this. These places are worth a look first.", ""]
            L += [f"{n}. {x['what']} In `{x['where']}`: \"{x['quote']}\" ({', '.join(x['cites'])}). **To confirm:** {x['check']} *Found by: {x['found_by']}.*" for n, x in enumerate(d["leads"], 1)]
        L += ["", "### What we do not know", ""] + ([f"- {m}" for m in d["missing_evidence"]] or ["- We found no gap that would change this recommendation."])
        if d.get("second_opinion"):
            L += ["", "### Second opinion (language model)", "", d["second_opinion"]["text"]]
        if d["alternatives"]:
            L += ["", "### Other explanations that were tested", ""] + _table(["Explanation", "Probability", "Why not"], [[x["explanation"], f"{x['probability']:.1%}", x["why_not"]] for x in d["alternatives"]])
        for o in r["options"]:
            L += ["", f"## 3. Recommended{tag}: option {o['id']}, {o['title']}" if o["recommended"] else f"### Option {o['id']}{tag}: {o['title']}", "", o["summary"], ""]
            for c in o["changes"]:
                L += [f"**Proposed change** (not applied) in `{c['where']}`: {c['what']}", "", "```diff" if c["patch"].lstrip().startswith(("---", "+", "-")) else "```", c["patch"], "```", ""]
            L += ["**Impact of this change**", ""] + [f"- {x}" for x in o["impact"]]
            L += ["", "**Bringing the data back**", ""] + [f"{n}. {x}" for n, x in enumerate(o["recovery"], 1)] + ["", "**Risks**", ""]
            L += _table(["Risk", "Likelihood", "Impact", "What we do about it", "Evidence"], [[x["risk"], x["likelihood"], x["impact"], x["mitigation"], x.get("evidence") or "-"] for x in o["risks"]])
            L += ["", "**How we check it (validation)**", ""]
            L += _table(["When", "Check", "Passes if", "Result right now"], [[{"before": "Before the change", "trial": "Trial hour", "after": "After the change"}[c["when"]], c["question"], c["pass_if"],
                                                                            (("passes: " if c["passes_now"] else "fails: ") + str(c["result_now"])) if c["passes_now"] is not None else "to be done"] for c in o["validation"]])
            L += ["", "**How we undo it (rollback)**", "", f"- When: {'; '.join(o['rollback']['when'])}", f"- How: {'; then '.join(o['rollback']['how'])}", *([f"- Takes about {o['rollback']['minutes']} minutes"] if o["rollback"]["minutes"] else [])]
            if o["recommended"] and any(c.get("sql") for c in o["validation"]):
                L += ["", "<details><summary>Read-only queries for the checks after the change</summary>", "", "```sql"] + [f"-- {c['question']}\n{c['sql']};" for c in o["validation"] if c.get("sql")] + ["```", "", "</details>"]
    if p["also_noticed"]:
        L += ["", "## Also noticed", ""] + [f"- {x}" for x in p["also_noticed"]]
    if not false_alarm:
        L += ["", "## 4. Timeline", ""] + _table(["Time (UTC)", "What", "Details"], [[e["ts"], e["kind"], e["text"]] for e in p["timeline"]])
    masked = ", ".join(f"{n} {KINDS.get(k, k.lower())}" for k, n in s["masked_values"].items()) or "none found in what the agent read"
    L += ["", "## 5. Safety record", "", f"- **Read-only:** {s['lookups']} lookups, {s['writes']} writes. The platform's fingerprint is {'identical' if s['platform_unchanged'] else 'DIFFERENT'} before and after (`{s['fingerprint_before']}`).",
          f"- **Masked values:** {masked}.", f"- **Text that tried to give the agent instructions:** {len(s['instructions_found_in_data'])} found" + (", ignored and listed here:" if s["instructions_found_in_data"] else ".")]
    L += [f"  - {x['found_in']}: \"{x['text']}\"" for x in s["instructions_found_in_data"]]
    c = p["citation_check"]
    L += [f"- **Citations:** {c['verified']} of {c['cited']} cited items were checked against what the lookups returned.", f"- **Prepared by:** Sherlock-RCA {p['prepared_by']['version']} ({p['prepared_by']['mode']}), settings `{p['prepared_by']['settings_hash']}`",
          "", "## 6. Your decision", "", "- [ ] Approve option ____", "- [ ] Reject, because ____", "- [ ] Send back, please look at ____", "", "Name and date: ____", "",
          f"The decision applies to exactly this package: `sha256 {p['integrity']['content_hash']}`"]
    return _friendly_times("\n".join(L) + "\n")


def _friendly_times(text: str) -> str:
    """2026-12-14T16:05:00Z reads better as 14 Dec 16:05. Code blocks keep the exact form."""
    parts = re.split(r"(```.*?```)", text, flags=re.S)
    return "".join(p if p.startswith("```") else _TIME.sub(lambda m: f"{int(m[2])} {_MONTHS[int(m[1]) - 1]} {m[3]}", p) for p in parts)


_TIME = re.compile(r"\b\d{4}-(\d\d)-(\d\d)T(\d\d:\d\d)(?::\d\d)?Z")
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
