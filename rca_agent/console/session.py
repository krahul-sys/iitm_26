"""One investigation as the console sees it: a platform, an agent working in its own thread, and the gate."""
from __future__ import annotations

import os
import random
import shutil
import tempfile
import threading
import time

from .. import approval
from ..agent import Agent
from ..benchmark import SOURCES, one, summary
from ..config import DETECT
from ..connectors import OutageConnector, connect
from ..detect import Baseline
from ..simulator import NOVEL, SCENARIOS, generate
from ..simulator.wording import UNKNOWN

NAMES = {
    "oom_after_memory_cut": "Job killed after its memory was cut", "schedule_paused": "Job quietly taken off its schedule", "column_renamed": "Source renames a column",
    "type_changed": "Source changes a column's type", "sql_defect": "Wrong SQL goes live", "code_defect": "Bug in a Python job", "dependency_upgrade": "Library upgrade breaks a job",
    "credential_rotated": "Key rotated, job locked out", "iam_role_removed": "Permission taken away", "network_blocked": "Firewall blocks a partner", "rate_limited": "Too many requests to a partner",
    "vendor_outage": "Partner API is down", "quota_exhausted": "Cloud quota used up", "cloud_incident": "Cloud service outage", "source_nulls": "Source sends empty values",
    "source_duplicates": "Source sends records twice", "silent_loss": "Something nobody wrote a playbook for", "planned_backfill": "False alarm: planned backfill",
    "transient_blip": "False alarm: one bad hour", "quiet_weekend": "False alarm: quiet weekend", "fault_during_maintenance": "Real fault hidden by planned work", "two_faults": "Two faults at once",
}
NAMES.update({"unknown_with_hint": "Something new, with a hint in the log", **{s: f"Something new: {UNKNOWN[s.removeprefix('unknown_')][0]}" for s in NOVEL}})
CHART_HOURS = 72


class Session:
    """Runs one investigation. `events` grows while the agent works; readers wait on `changed`."""

    def __init__(self, out: str, options: dict, data: str | None = None, platform: "Session | None" = None, rework: dict | None = None):
        self.id = f"{int(time.time() * 1000):x}{random.randrange(4096):03x}"
        self.out, self.options, self.rework = out, options, rework
        self.events: list[dict] = []
        self.changed = threading.Condition()
        self.done = False
        self.package = self.folder = self.record = self.error = None
        if platform:                                                       # look again at the same platform
            self.root, self.truth, self.owned = platform.root, platform.truth, False
        elif data:
            self.root, self.truth, self.owned = data, None, False
        else:
            self.root, self.owned = tempfile.mkdtemp(prefix="platform_"), True
            self.truth = generate(self.root, options.get("scenario") or "random", options.get("seed"), layout=options.get("layout") or "random",
                                  hostile=bool(options.get("hostile")), decoys=bool(options.get("decoys")))
        self.source = connect(self.root)
        self.map = self._map()
        threading.Thread(target=self._work, name=f"agent-{self.id}", daemon=True).start()

    # -- the agent's thread
    def _work(self):
        try:
            reviewer = None
            if self.options.get("llm"):
                from ..llm import Reviewer
                reviewer = Reviewer()
            source = connect(self.root)
            down = [s for s in self.options.get("down") or [] if s in SOURCES]
            agent = Agent(OutageConnector(source, down) if down else source, on_event=self._emit, reviewer=reviewer, rework=self.rework)
            started = time.perf_counter()
            try:
                self.package = agent.run()
            finally:
                agent.close()
            self.seconds = time.perf_counter() - started
            self.folder = approval.save(self.package, agent.trace, os.path.join(self.out, self.package["package_id"] + "-" + self.id[-5:]))
        except Exception as e:                                             # show it on the page instead of losing it in the terminal
            self.error = f"{type(e).__name__}: {e}"
        with self.changed:
            self.done = True
            self.changed.notify_all()

    def _emit(self, event):
        with self.changed:
            self.events.append(event)
            self.changed.notify_all()

    # -- what the page asks for
    def _map(self) -> dict:
        lineage, alert = self.source.lineage(), self.source.alert()
        keep = ("id", "type", "job", "owner", "tier", "system", "host")
        return {"nodes": [{k: n[k] for k in keep if n.get(k) is not None} for n in lineage["nodes"]], "edges": lineage["edges"],
                "alert": {k: alert.get(k) for k in ("alert_id", "ts", "asset", "metric", "value", "condition")}}

    def series(self, asset: str, metric: str | None = None) -> dict:
        """The last days of one metric, next to what is normal for each hour."""
        names = self.source.metric_names(asset)
        metric = metric if metric in names else next((m for m in ("row_count", "api_error_rate", "freshness_min") if m in names), names[0] if names else None)
        rows = self.source.series(asset, metric) if metric else []
        if not rows:
            return {"asset": asset, "metric": metric, "metrics": names, "points": []}
        base = Baseline(metric, rows[:max(1, len(rows) - DETECT["evaluation_hours"])])
        points = []
        for ts, v in rows[-CHART_HOURS:]:
            mid, spread = base.at(ts)
            points.append([ts, round(v, 4), round(mid, 4), round(max(0.0, mid - DETECT["z_threshold"] * spread), 4), round(mid + DETECT["z_threshold"] * spread, 4)])
        return {"asset": asset, "metric": metric, "metrics": names, "points": points}

    def decide(self, body: dict) -> dict:
        if not self.package:
            raise approval.GateError("the package is not ready yet")
        self.record = approval.decide(self.package, str(body.get("decision")), str(body.get("by") or ""), body.get("options") or {}, str(body.get("comment") or ""), self.folder)
        return self.record

    def answer(self) -> dict:
        """What was really broken. Only available once the agent has committed itself."""
        if not self.package:
            raise approval.GateError("not before the agent has finished")
        if not self.truth:
            return {"known": False}
        found = [(f["diagnosis"]["failure_class"], f["diagnosis"]["location"]) for f in self.package["faults"]]
        faults = [{"where": f["where"], "what": f["trigger"], "since": f["start"], "found": (f["class"], f["where"]) in found} for f in self.truth["faults"]]
        return {"known": True, "scenario": NAMES[self.truth["scenario"]], "seed": self.truth["seed"], "false_alarm": self.truth["false_alarm"], "faults": faults,
                "right": self.package["incident"]["verdict"] == "false_alarm" if self.truth["false_alarm"] else all(f["found"] for f in faults) and len(found) == len(faults)}

    def close(self):
        self.source.close()
        if self.owned:
            shutil.rmtree(self.root, ignore_errors=True)


def stress_test(start: int, hard: bool = True):
    """One new random incident of every kind, one after the other. Yields a row per incident, then the totals."""
    rows = []
    for i, scenario in enumerate(SCENARIOS):
        r = one({"scenario": scenario, "seed": start + i, "words": "unseen", "decoys": hard, "hostile": hard, "at_alert": True, "twin": True})
        rows.append(r)
        yield {"scenario": NAMES[scenario], "seed": r["seed"], "cause": r["class_ok"], "place": r["where_ok"], "fix": r["fix_ok"], "seconds": r["seconds"], "lookups": r["tool_calls"],
               "claims": r["claims"], "found": [{"class": c, "where": w} for c, w in r["got"]], "false_alarm": scenario in ("planned_backfill", "transient_blip", "quiet_weekend"),
               "leaks": r["leaks"], "planted": r["planted"], "unchanged": r["unchanged"], "hostile_found": r["hostile_found"]}
    yield {"total": summary(rows)}
