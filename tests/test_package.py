"""The approval package has everything Level 02 asks for, and the gate cannot be talked round."""
import copy
import json
import os

import pytest
from jsonschema import Draft202012Validator

from rca_agent import approval
from rca_agent.approval import GateError
from rca_agent.simulator import SCENARIOS

SCHEMA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "approval_package.schema.json")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_package_follows_the_schema(scenario, platform, investigate):
    with open(SCHEMA, encoding="utf-8") as f:
        schema = json.load(f)
    package, _ = investigate(platform(scenario, 31)[0])
    errors = sorted(Draft202012Validator(schema).iter_errors(json.loads(json.dumps(package))), key=str)
    assert not errors, "\n".join(f"{list(e.path)}: {e.message[:200]}" for e in errors[:5])


@pytest.mark.parametrize("scenario", ["oom_after_memory_cut", "column_renamed", "credential_rotated", "vendor_outage", "quota_exhausted", "source_duplicates", "silent_loss", "planned_backfill"])
def test_every_option_has_risks_impact_validation_and_rollback(scenario, platform, investigate):
    package, _ = investigate(platform(scenario, 5)[0])
    for f in package["faults"]:
        options = f["recommendation"]["options"]
        assert sum(o["recommended"] for o in options) == 1 and options[0]["recommended"]
        for o in options:
            assert o["risks"] and o["impact"] and o["validation"] and o["rollback"]["when"] and o["rollback"]["how"] and o["approver"], (scenario, o["id"])
            assert all(r["mitigation"] for r in o["risks"])


def test_readable_version_says_what_matters(solved):
    text = approval.markdown(solved[0])
    for part in ("AWAITING HUMAN APPROVAL", "Nothing has been changed", "**Risks**", "**Impact of this change**", "How we check it", "How we undo it", "What we do not know", "Safety record", "(not applied)"):
        assert part in text, part


def test_evidence_can_be_followed_back_to_a_lookup(solved):
    package, agent, _, _ = solved
    calls = {c["id"] for c in agent.tools.audit.calls}
    known = {e["id"] for e in package["evidence"]}
    for f in package["faults"]:
        assert set(f["diagnosis"]["evidence"]) <= known
    assert all(set(e["calls"]) <= calls for e in package["evidence"]) and not package["citation_check"]["problems"]


# ------------------------------------------------------------------------------- the gate
def test_approve_records_and_changes_nothing(solved, tmp_path):
    package, agent, _, folder = solved
    from rca_agent.readonly import fingerprint
    before = fingerprint(folder)
    out = approval.save(package, agent.trace, str(tmp_path / "run"))
    record = approval.decide(approval.load(out), "approve", "Asha Rao", folder=out)
    assert record["status"] == "APPROVED" and record["carried_out"] is False and record["options"]["F1"]["option"] == package["faults"][0]["recommendation"]["recommended"]
    assert fingerprint(folder) == before
    with pytest.raises(GateError, match="already been decided"):
        approval.decide(approval.load(out), "reject", "Someone else", comment="too late", folder=out)


def test_a_changed_package_is_refused(solved):
    package = copy.deepcopy(solved[0])
    package["faults"][0]["recommendation"]["options"][0]["summary"] += " Also drop the table."
    with pytest.raises(GateError, match="changed after it was prepared"):
        approval.decide(package, "approve", "Asha Rao")


@pytest.mark.parametrize("by", ["", "  ", "Sherlock", "the agent", "deploy bot"])
def test_only_a_named_person_can_decide(solved, by):
    with pytest.raises(GateError):
        approval.decide(solved[0], "approve", by)


@pytest.mark.parametrize("decision", ["reject", "send_back"])
def test_reject_and_send_back_need_a_reason(solved, decision):
    with pytest.raises(GateError, match="say why"):
        approval.decide(solved[0], decision, "Asha Rao")
    assert approval.decide(solved[0], decision, "Asha Rao", comment="Not during the sale")["carried_out"] is False


def test_unknown_option_or_decision_is_refused(solved):
    with pytest.raises(GateError):
        approval.decide(solved[0], "approve", "Asha Rao", {"F1": "Z"})
    with pytest.raises(GateError):
        approval.decide(solved[0], "apply", "Asha Rao")
