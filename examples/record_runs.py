"""Writes the example packages and the demo page that works without Python.

    python examples/record_runs.py

For each incident below, the real agent runs once on a simulated platform with decoys and hostile text. The
approval package and the reasoning trace go to examples/incidents, unchanged. The same runs are put into a copy
of the console page in docs/demo, which can be hosted anywhere.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from rca_agent.console.session import NAMES, Session, stress_test            # noqa: E402

INCIDENTS = [                                                                # (folder, scenario, seed, kind of failure in the problem statement)
    ("01-pipeline-memory-cut", "oom_after_memory_cut", 101, "Data pipeline failure"),
    ("02-schema-column-renamed", "column_renamed", 102, "Schema or data-contract change"),
    ("03-sql-wrong-logic", "sql_defect", 103, "SQL or transformation error"),
    ("04-cloud-quota-used-up", "quota_exhausted", 104, "GCP service degradation or misconfiguration"),
    ("05-access-key-rotated", "credential_rotated", 105, "Authentication and permissions"),
    ("06-network-rule-removed", "network_blocked", 106, "Connectivity, infrastructure and configuration change"),
    ("07-api-rate-limit", "rate_limited", 107, "API failure, rate limit or dependency"),
    ("08-source-sends-empty-values", "source_nulls", 108, "Data quality"),
    ("09-code-library-upgrade", "dependency_upgrade", 109, "Framework or application code defect"),
    ("10-false-alarm", "planned_backfill", 110, "No incident: planned work"),
    ("11-two-faults-at-once", "two_faults", 111, "Two independent causes"),
    ("12-not-explained", "silent_loss", 112, "A failure nobody wrote a playbook for"),
]
STRESS_SEED = 8_412_000


def record(scenario: str, seed: int, out: str) -> Session:
    s = Session(out, {"scenario": scenario, "seed": seed, "layout": "random", "decoys": True, "hostile": True})
    with s.changed:
        s.changed.wait_for(lambda: s.done, timeout=120)
    if s.error:
        raise SystemExit(f"{scenario}: {s.error}")
    return s


def charts(s: Session) -> dict:
    """The main metrics of every asset, for the chart."""
    alert, out = s.map["alert"], {}
    for n in s.map["nodes"]:
        names = s.source.metric_names(n["id"])
        first = s.series(n["id"])["metric"]
        wanted = [m for m in [alert["metric"] if n["id"] == alert["asset"] else first, first, *[m for m in names if m.startswith(("null_rate", "duplicate_rate", "freshness"))][:4]] if m in names]
        if wanted:
            out[n["id"]] = {m: s.series(n["id"], m)["points"] for m in dict.fromkeys(wanted)}
    return out


def main():
    incidents, demo, tmp = os.path.join(HERE, "incidents"), os.path.join(ROOT, "docs", "demo"), tempfile.mkdtemp()
    shutil.rmtree(incidents, ignore_errors=True)
    shutil.rmtree(demo, ignore_errors=True)
    shutil.copytree(os.path.join(ROOT, "rca_agent", "console", "web"), demo)
    runs, rows = {}, []
    try:
        for folder, scenario, seed, kind in INCIDENTS:
            s = record(scenario, seed, tmp)
            shutil.copytree(s.folder, os.path.join(incidents, folder))
            files = {}
            for name in ("approval_package.md", "reasoning_trace.md"):
                with open(os.path.join(s.folder, name), encoding="utf-8") as f:
                    files[name] = f.read()
            answer, p = s.answer(), s.package
            runs[scenario] = {"name": NAMES[scenario], "map": s.map, "events": s.events, "package": p, "seconds": round(s.seconds, 3), "series": charts(s), "answer": answer, "files": files}
            broken = "; ".join(f"`{f['where']}`: {f['what']}" for f in answer["faults"]) or "nothing"
            said = "; ".join((f["diagnosis"]["trigger"] or ("false alarm" if p["incident"]["verdict"] == "false_alarm" else "not explained, needs a person")) for f in p["faults"])
            rows.append(f"| [{folder}](incidents/{folder}/approval_package.md) | {kind} | {broken} | {said} | {', '.join(format(f['diagnosis']['confidence'], '.0%') for f in p['faults'])} | "
                        f"{p['usage']['tool_calls']} | [trace](incidents/{folder}/reasoning_trace.md) |")
            print(f"{folder:<32} {'right' if answer['right'] else 'WRONG'}  {said}")
            s.close()
        stress = list(stress_test(STRESS_SEED))
        with open(os.path.join(demo, "runs.js"), "w", encoding="utf-8", newline="\n") as f:
            f.write("/* Recorded by examples/record_runs.py. */\n" + f"window.RUNS = {json.dumps(runs, ensure_ascii=False, separators=(',', ':'), default=str)};\nwindow.STRESS = {json.dumps(stress, ensure_ascii=False, separators=(',', ':'))};\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    shutil.copy(os.path.join(HERE, "recorded.js"), demo)
    page = os.path.join(demo, "index.html")
    with open(page, encoding="utf-8") as f:
        text = f.read()
    with open(page, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace('<script src="app.js">', '<script src="runs.js"></script>\n<script src="recorded.js"></script>\n<script src="app.js">'))
    with open(os.path.join(HERE, "README.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join([
            "# Examples", "",
            "## Approval packages and reasoning traces", "",
            "Written by the agent, not edited by hand. Each folder holds the approval package (`.json` for machines, `.md` for people) and the full reasoning trace. All are `AWAITING_APPROVAL`: the agent stops there.",
            "The platforms are simulated. Each one also contains harmless changes that look suspicious and text that tries to give the agent instructions. The agent was not told what was broken.", "",
            "| Incident | Kind of failure | What was really broken | What the agent said | Confidence | Lookups | Reasoning |", "|---|---|---|---|---|---|---|", *rows, "",
            "Re-create all of them with `python examples/record_runs.py`.", "",
            "## More", "",
            "- [own_data](own_data): the same agent on exports from other tools, connected with one `sources.json`. See [docs/BRING_YOUR_OWN_DATA.md](../docs/BRING_YOUR_OWN_DATA.md).",
            "- [add_a_failure_class.py](add_a_failure_class.py): teaches the agent a new kind of failure in one file, without touching the package.", ""]))


if __name__ == "__main__":
    main()
