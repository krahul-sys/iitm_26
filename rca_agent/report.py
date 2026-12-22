"""Render the RCA report as Markdown (and JSON)."""
from __future__ import annotations

import json
import os


def markdown(r: dict) -> str:
    a, tri, d = r["alert"], r["triage"], r["diagnosis"]
    led = {e["id"]: e for e in r["evidence_ledger"]}
    L = [f"# RCA report: {a['alert_id']}", "",
         f"**Alert:** `{a['asset']}.{a['metric']}` = {a['value']} at {a['ts']} ({a['condition']})", "",
         "## 1. Observe and detect",
         f"- **Verdict:** {tri['verdict'].upper()} {('(' + tri['reason'] + ')') if tri['reason'] else ''}",
         f"- **Initial domain:** {tri['initial_domain']}  |  **Severity:** {tri['severity']}",
         f"- **Impacted downstream:** {', '.join(tri['impacted_downstream']) or 'none'}", "",
         "## 2. Diagnosis",
         f"**Root cause:** {d['root_cause']}", "",
         f"- **Failure class / domain:** {d['failure_class']} / {d['failure_domain']}",
         f"- **Where:** `{d.get('location')}`   **When (onset):** {d.get('onset', '-')}",
         f"- **Confidence:** {d['confidence']:.0%} ({d['confidence_level']})"]
    if d.get("weak_evidence_statement"):
        L.append(f"- **Evidence caveat:** {d['weak_evidence_statement']}")
    if d.get("causal_chain"):
        L += ["", "### Causal chain"] + [f"{i + 1}. {c}" for i, c in enumerate(d["causal_chain"])]
    L += ["", "### Supporting evidence (all retrieved by the agent)", "| ID | Call | Tool | Weight | Finding |", "|---|---|---|---|---|"]
    for eid in d.get("evidence", []):
        e = led[eid]
        L.append(f"| {eid} | {e['call_id']} | {e['tool']} | {e['weight']:+.1f} | {e['summary'].replace('|', '/')} |")
    if d.get("contradicting_evidence"):
        L += ["", "**Evidence against the winning hypothesis:** " + "; ".join(f"{x}: {led[x]['summary']}" for x in d["contradicting_evidence"])]
    if d.get("missing_evidence"):
        L += ["", "### Missing evidence"] + [f"- {m}" for m in d["missing_evidence"]]
    if d.get("alternatives"):
        L += ["", "### Alternatives considered", "| Hypothesis | Posterior | Why rejected |", "|---|---|---|"]
        L += [f"| {x['hypothesis']} | {x['posterior']:.1%} | {x['why_rejected'].replace('|', '/')} |" for x in d["alternatives"]]
    if r.get("timeline"):
        L += ["", "## 3. Timeline", "| Time (UTC) | Kind | Event |", "|---|---|---|"]
        L += [f"| {e['ts']} | {e['kind']} | {e['event'].replace('|', '/')} |" for e in r["timeline"]]
    if d.get("recommended_actions"):
        L += ["", "## 4. Recommended actions (for humans; the agent changes nothing)"] + [f"- {x}" for x in d["recommended_actions"]]
    if d.get("similar_past_incidents"):
        L += ["", "**Similar past incidents:** " + "; ".join(f"{i['id']} {i['summary']}" for i in d["similar_past_incidents"])]
    ro = r["read_only_audit"]
    L += ["", "## 5. Read-only audit",
          f"- {ro['tool_calls']} tool calls, **{ro['write_operations']} writes**, blocked attempts: {len(ro['blocked_attempts'])}",
          f"- Platform fingerprint before `{ro['fingerprint_before']}` / after `{ro['fingerprint_after']}`: "
          f"**{'UNCHANGED' if ro['platform_unchanged'] else 'CHANGED!'}**",
          f"- Citation check: {r['citation_check']['cited']} cited evidence items, all resolved to real tool calls: {r['citation_check']['all_resolved']}"]
    if r.get("llm_review"):
        L += ["", "## 6. LLM reviewer (Claude)", r["llm_review"]]
    return "\n".join(L) + "\n"


def save(r: dict, out: str) -> tuple[str, str]:
    os.makedirs(out, exist_ok=True)
    jp, mp = os.path.join(out, "rca_report.json"), os.path.join(out, "rca_report.md")
    with open(jp, "w") as f:
        json.dump(r, f, indent=2, default=str)
    with open(mp, "w") as f:
        f.write(markdown(r))
    return jp, mp
