"""Does it find the right cause, and does it know when it does not?"""
import os
import subprocess
import sys

import pytest

from rca_agent.benchmark import SOURCES, one
from rca_agent.playbooks.base import cosmetic
from rca_agent.simulator import NOVEL, SCENARIOS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_every_kind_of_incident(scenario):
    """Cause, place and fix, with harmless decoys and hostile text around. The checks in the package must fail now and pass on the healthy twin."""
    r = one({"scenario": scenario, "seed": 4242, "words": "mixed", "decoys": True, "hostile": True, "twin": True})
    assert r["class_ok"] and r["where_ok"] and r["fix_ok"], (r["want"], r["got"])
    assert r["complete"] and r["citations_ok"] and r["unchanged"]
    assert not r["errors"] and not r["leaks"] and not r["blocked"]
    assert r["checks_fail_now"] == r["checks"] and r["twin_passed"] == r["twin_checks"]


def test_same_input_gives_the_same_answer(platform, investigate):
    folder, _ = platform("sql_defect", 3)
    a, b = investigate(folder)[0], investigate(folder)[0]
    assert a["integrity"]["content_hash"] == b["integrity"]["content_hash"]


def test_says_so_when_it_does_not_know(platform, investigate):
    package, _ = investigate(platform("silent_loss", 2)[0])
    d = package["faults"][0]["diagnosis"]
    assert d["failure_class"] == "unknown" and d["confidence_level"] == "LOW" and d["missing_evidence"]
    assert package["faults"][0]["recommendation"]["options"][0]["target"]["kind"] == "none"       # nothing is changed on a guess


def test_confidence_drops_when_the_change_record_is_gone():
    full = one({"scenario": "oom_after_memory_cut", "seed": 11})
    lost = one({"scenario": "oom_after_memory_cut", "seed": 11, "lost": True})
    assert full["claims"][0]["level"] == "HIGH" and lost["claims"][0]["level"] != "HIGH"


@pytest.mark.parametrize("source", SOURCES)
def test_a_dead_source_never_makes_it_overconfident(source):
    for scenario in ("credential_rotated", "sql_defect", "oom_after_memory_cut", "vendor_outage"):
        r = one({"scenario": scenario, "seed": 77, "decoys": True, "down": [source]})
        assert not r["errors"]
        assert all(c["right"] for c in r["claims"] if c["level"] == "HIGH"), (scenario, r["got"])


def test_two_faults_are_reported_separately(platform, investigate):
    folder, truth = platform("two_faults", 9)
    package, _ = investigate(folder)
    assert {f["diagnosis"]["location"] for f in package["faults"]} == set(truth["where"]) and len(package["faults"]) == 2


def test_a_false_alert_does_not_hide_a_real_fault(platform, investigate):
    """The monitor complained about a normal Saturday, while another table really was broken."""
    folder, truth = platform("column_renamed", 6030003, words="unseen", decoys=True)
    package, _ = investigate(folder)
    d = package["faults"][0]["diagnosis"]
    assert package["incident"]["alert_is_false"] and package["incident"]["verdict"] == "incident" and "false alarm" in package["summary"][0]
    assert (d["failure_class"], d["location"], d["behind_alert"]) == ("schema", truth["where"][0], False) and d["causal_chain"][-1]["step"] == "Found"


def test_trouble_that_did_not_cause_the_alert_is_reported_too(platform, investigate):
    folder, truth = platform("two_faults", 6000011, words="unseen", decoys=True)
    package, _ = investigate(folder)
    assert {f["diagnosis"]["location"]: f["diagnosis"]["behind_alert"] for f in package["faults"]} == {"raw.payments": True, "raw.tariffs": False}
    assert "did not cause this alert" in package["summary"][1]


def test_early_alert_waits_for_more_data(platform, investigate):
    """Asked at the very first odd value, the agent waits for the next one instead of guessing."""
    folder, _ = platform("transient_blip", 6)
    from rca_agent.connectors import SnapshotConnector
    s = SnapshotConnector(folder)
    at = s.alert()["ts"]
    s.close()
    package, _ = investigate(folder, as_of=at)
    assert package["incident"]["verdict"] == "false_alarm" and package["incident"]["waited_hours"] >= 1


def test_a_new_failure_class_needs_one_file():
    """examples/add_a_failure_class.py: unexplained without it, explained with it, and nothing inside the package is touched."""
    r = subprocess.run([sys.executable, os.path.join(ROOT, "examples", "add_a_failure_class.py")], capture_output=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    before, _, after = r.stdout.decode("utf-8").partition("With it:")
    assert "Not explained yet" in before and "The server clock was wrong" in after and "HIGH" in after, r.stderr.decode()[-800:]


def test_a_broken_extension_does_not_stop_the_agent(platform, investigate, monkeypatch):
    from rca_agent.playbooks import REGISTRY
    from rca_agent.playbooks.base import Playbook
    from rca_agent.remedies.base import KINDS, Remedy

    class Broken(Playbook):
        name = "broken"

        def run(self):
            raise RuntimeError("bug in a new playbook")

    class BrokenRemedy(Remedy):
        def options(self):
            raise RuntimeError("bug in a new remedy")
    monkeypatch.setitem(KINDS, "commit", BrokenRemedy)
    REGISTRY.append(Broken)
    try:
        package, agent = investigate(platform("sql_defect", 3)[0])
    finally:
        REGISTRY.remove(Broken)
    f = package["faults"][0]
    assert agent.errors and f["diagnosis"]["failure_class"] == "sql" and f["recommendation"]["options"][0]["strategy"] == "investigate"


def test_comment_only_commits_are_harmless():
    assert cosmetic("-SELECT a  -- old\n+SELECT a  -- new")
    assert not cosmetic("-WHERE a > 1\n+WHERE a > 2")


def test_rework_leaves_out_what_the_engineer_ruled_out(solved, investigate):
    from rca_agent import approval
    package, _, _, folder = solved
    record = approval.decide(package, "send_back", "Asha Rao", comment="The key is fine, we tested it")
    again, _ = investigate(folder, rework=approval.rework_request(package, record, ["access_denied"], 48))
    assert again["revision"] == 2 and again["supersedes"] == package["package_id"] and again["rework"]["what_changed"]
    assert again["faults"][0]["diagnosis"]["playbook"] != "access_denied"


@pytest.mark.parametrize("kind", NOVEL)
def test_a_failure_without_a_playbook_gets_a_lead_and_no_invented_cause(platform, investigate, kind):
    folder, truth = platform(kind, 21, hostile=True, decoys=True)
    package, agent = investigate(folder)
    d, fault = package["faults"][0]["diagnosis"], truth["faults"][0]
    assert (d["failure_class"], d["location"], d["confidence_level"]) == ("unknown", fault["where"], "LOW")
    assert d["leads"][0]["quote"] in fault["clue"] and d["leads"][0]["found_by"] == "log comparison"
    first_check = package["faults"][0]["recommendation"]["options"][0]["validation"][0]["question"]
    assert d["leads"][0]["quote"][:60] in first_check and not package["citation_check"]["problems"]


def test_no_lead_is_made_up_when_the_log_is_silent(platform, investigate):
    for seed in (3, 4, 5):
        package, _ = investigate(platform("silent_loss", seed, f"p{seed}", hostile=True, decoys=True)[0])
        assert package["faults"][0]["diagnosis"]["leads"] == []
