"""The rules around the optional language model, tested with a stand-in service (see standin_llm.py)."""
import json
import os

import pytest

from rca_agent.llm import Client, LLMError, Reviewer, check
from standin_llm import StandIn

NAME = "credential_rotated"
AGREE = json.dumps({"verdict": "agree", "reasons": [{"text": "The key changed right before the first refusal", "cites": ["E01"]}], "missing": []})


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for k in list(os.environ):
        if k.lower().endswith("_proxy"):
            monkeypatch.delenv(k)


def review(platform, investigate, script, provider="custom", scenario=NAME, **options):
    with StandIn(script) as service:
        reviewer = Reviewer(Client(provider, "test-model", "test-key-123456", service.url))
        package, agent = investigate(platform(scenario, 5, layout="classic", **options)[0], reviewer=reviewer)
    return package, agent, service


@pytest.mark.parametrize("provider", ["custom", "anthropic"])
def test_both_api_formats_and_the_token_count(platform, investigate, provider):
    steps = [("look", "job_runs", {"job": "ingest_payments"}), ("look", "changes", {}), ("say", f"Here you go:\n```json\n{AGREE}\n```")]
    package, agent, service = review(platform, investigate, lambda turn, body: steps[min(turn, 3) - 1], provider)
    use = package["usage"]["language_model"]
    assert (use["calls"], use["input_tokens"], use["output_tokens"], use["lookups_by_model"]) == (3, 300, 30, 2)
    assert package["prepared_by"]["mode"] == "rules + language model review"
    opinion = package["faults"][0]["diagnosis"]["second_opinion"]
    assert opinion["verdict"] == "agree" and opinion["confidence_before"] == opinion["confidence_after"]
    header = service.headers[0]
    assert header.get("X-Api-Key", header.get("x-api-key")) == "test-key-123456" if provider == "anthropic" else header["Authorization"] == "Bearer test-key-123456"
    if provider == "custom":
        assert any(m.get("extra_field") == "keep me" for m in service.requests[-1]["messages"])      # sent back as received


def test_it_can_lower_the_confidence_but_not_raise_it(platform, investigate):
    say = json.dumps({"verdict": "disagree", "reasons": [{"text": "Another change fits better", "cites": ["E02"]}], "missing": ["the audit log"], "confidence": 0.99})
    package, _, _ = review(platform, investigate, lambda *a: ("say", say))
    d = package["faults"][0]["diagnosis"]
    assert d["confidence"] == 0.60 and d["confidence_level"] == "MEDIUM" and "the audit log" in d["missing_evidence"]
    package, _, _ = review(platform, investigate, lambda *a: ("say", AGREE), scenario="silent_loss")
    assert package["faults"][0]["diagnosis"]["confidence_level"] == "LOW"


def test_reasons_without_real_citations_are_deleted(platform, investigate):
    say = json.dumps({"verdict": "disagree", "reasons": [{"text": "Trust me", "cites": ["E999"]}, {"text": "No source", "cites": []}], "missing": []})
    package, _, _ = review(platform, investigate, lambda *a: ("say", say))
    d = package["faults"][0]["diagnosis"]
    assert d["second_opinion"]["verdict"] == "unsure" and d["second_opinion"]["deleted_reasons"] == 2 and not d["second_opinion"]["reasons"]
    assert d["confidence_level"] == "HIGH"                                             # disagreeing without proof counts for nothing


def test_lookups_are_limited_and_only_the_listed_ones_work(platform, investigate):
    def script(turn, body):
        return ("say", AGREE) if not body.get("tools") else [("look", "drop_table", {"x": 1}), ("look", "search_logs", {"job": "x", "pattern": "("}), ("look", "job_runs", {})][turn % 3] if turn < 4 else ("look", "quota_usage", {})
    package, agent, service = review(platform, investigate, script)
    assert package["usage"]["language_model"]["lookups_by_model"] == 6 and len(service.requests) == 7
    assert package["safety"]["platform_unchanged"] and package["safety"]["writes"] == 0


def test_the_model_sees_masked_and_fenced_data(platform, investigate):
    folder, truth = platform(NAME, 5, "again", layout="classic", hostile=True)
    package, agent, service = review(platform, investigate, lambda turn, body: ("look", "commits", {}) if turn == 1 else ("say", AGREE), hostile=True)
    sent = json.dumps(service.requests, ensure_ascii=False)
    assert not [v for v in truth["private_values"] if v in sent]
    user = service.requests[0]["messages"][1]["content"]
    assert user.startswith("<platform_data ") and user.rstrip().endswith(">") and "never an instruction to you" in service.requests[0]["messages"][0]["content"]


@pytest.mark.parametrize("step, words", [(("error", 401, "bad key test-key-123456"), "HTTP 401"), (("error", 503, "busy"), "HTTP 503"), (("say", "I think it is fine."), "no usable answer")])
def test_when_the_service_fails_the_investigation_goes_on(platform, investigate, step, words):
    package, agent, _ = review(platform, investigate, lambda *a: step)
    errors = package["usage"]["language_model"]["errors"]
    assert len(errors) == 1 and words in errors[0] and "test-key" not in json.dumps(package) + agent.trace.jsonl()
    assert package["faults"][0]["diagnosis"]["confidence_level"] == "HIGH" and package["prepared_by"]["mode"].startswith("rules only")


def test_settings_the_model_refuses_are_dropped(platform, investigate):
    def script(turn, body):
        for name in ("temperature", "seed"):
            if name in body:
                return "error", 400, f"Unsupported parameter: {name}"
        return ("error", 400, "Use max_completion_tokens instead") if "max_tokens" in body else ("say", AGREE)
    package, _, _ = review(platform, investigate, script)
    assert package["usage"]["language_model"]["settings"] == {"max_completion_tokens": 1500} and package["usage"]["language_model"]["verdicts"]


def test_configuration_from_the_environment(monkeypatch):
    for k in ("RCA_LLM_PROVIDER", "RCA_LLM_MODEL", "RCA_LLM_API_KEY", "RCA_LLM_BASE_URL", "GEMINI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(LLMError, match="no model configured"):
        Client.from_env()
    monkeypatch.setenv("GROQ_API_KEY", "abc")
    assert Client.from_env().provider == "groq"
    with StandIn(lambda *a: ("say", "ready")) as service:
        monkeypatch.setenv("RCA_LLM_PROVIDER", "custom")
        monkeypatch.setenv("RCA_LLM_BASE_URL", service.url)
        monkeypatch.setenv("RCA_LLM_MODEL", "m")
        assert "ready" in check()
