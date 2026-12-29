"""How to teach the agent a new kind of failure: one class for the diagnosis, one for the fix.

The simulator can plant a fault for which there is no playbook: rows land in the wrong hour because a server
clock is wrong. Out of the box the agent says honestly that it cannot explain it. This file adds what is
missing and runs the same incident again. Nothing inside `rca_agent` is touched.

    python examples/add_a_failure_class.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rca_agent.agent import Agent                                                   # noqa: E402
from rca_agent.config import REMEDY                                                 # noqa: E402
from rca_agent.playbooks.base import Playbook, first_line, register                  # noqa: E402
from rca_agent.remedies.base import Option, Remedy, handles                         # noqa: E402
from rca_agent.simulator import generate                                            # noqa: E402
from rca_agent.timeutil import shift                                                 # noqa: E402

CLOCK = r"clock (?:is )?(?:off|wrong|skew)|system time .{0,40}(?:ahead|behind)|ntp.{0,40}(?:unsynchroni[sz]ed|offset)"


# ------------------------------------------------------------------------------- 1. how does this failure look?
class ClockSkew(Playbook):
    name, failure_class, label = "clock_skew", "infra", "Infrastructure or configuration change"
    mechanism = "rows are stamped with the wrong hour, so they land in another partition and seem to be missing"

    def run(self):
        logs = self.tools.search_logs(self.fault.job, CLOCK, since=shift(self.fault.onset, hours=-2))
        if not logs:
            self.against(logs, f"No sign of a wrong clock in the log of {self.fault.job}", 2.5)
            return self.h
        self.support(logs, f"The log reports a wrong clock: {first_line(logs)}", 3.0, logs[0][:20], [logs[0][:50]])
        runs = self.runs()
        if runs and all(r["status"] == "SUCCESS" for r in runs):
            self.support(runs, f"{self.fault.job} finishes without errors while rows go missing, as expected when they are only stamped wrongly", 1.5, quotes=["SUCCESS"])
        self.because("the server clock was wrong", logs[0][:20], kind="clock")
        return self.h


# ------------------------------------------------------------------------------- 2. what can be done about it?
class FixTheClock(Remedy):
    def options(self):
        job, table = self.fault.job, self.fault.table
        return [Option(
            "Correct the clock and re-stamp the affected hours", "repair", f"Bring the clock of the server that runs {job} back in step, then load the affected hours of {table} again.",
            changes=[{"where": f"server of {job}", "what": "synchronise with the company time server", "patch": "chronyc makestep"}], impact=self.effects("the clock of one server"), recovery=self.recovery(),
            risks=[self.risk("Other jobs on this server see time jump", "medium", "medium", "Do it between two runs and restart the jobs on this server")] + self.common_risks(),
            validation=[self.check("before", "Is the server really off?", "it differs from the time server by more than one minute")] + self.trial_hour() + self.checks_after(),
            rollback={"when": ["jobs fail right after the change"], "how": ["Take the server out of rotation; the other servers have the right time"], "minutes": 10},
            minutes=REMEDY["minutes"]["config"] + self.rerun_minutes(), undo="in about 10 minutes, by taking the server out of rotation", approver="Platform team", evidence=self.cause_ids, target={"kind": "clock", "job": job})]


def main():
    folder = tempfile.mkdtemp()
    try:
        truth = generate(folder, "silent_loss", 5, layout="classic")
        fault = truth["faults"][0]
        with open(os.path.join(folder, "lineage.json"), encoding="utf-8") as f:
            job = next(n["job"] for n in json.load(f)["nodes"] if n["id"] == fault["where"])
        with open(os.path.join(folder, "logs", f"{job}.log"), "a", encoding="utf-8") as f:
            f.write(f"{shift(fault['start'], minutes=4)} WARN  [{job}] ntp: system time is 3602 s ahead of the time server\n")

        def show(title):
            agent = Agent(folder)
            package = agent.run()
            agent.close()
            d, o = package["faults"][0]["diagnosis"], package["faults"][0]["recommendation"]["options"][0]
            print(f"{title}\n  {d['root_cause']}\n  Confidence {d['confidence']:.0%} ({d['confidence_level']}). Recommended: {o['title']}. Status: {package['status']}\n")
            return package
        show("Without the new class:")
        register(ClockSkew)
        handles("clock")(FixTheClock)
        return show("With it:")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
