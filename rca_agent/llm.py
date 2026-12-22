"""
Optional LLM layer (Claude). The deterministic agent already produces a cited diagnosis; with --llm and
ANTHROPIC_API_KEY set, Claude acts as an investigating reviewer:
  * it receives the alert, triage, ranked hypotheses and the evidence ledger,
  * it may call the SAME read-only tools (max 6 calls) to confirm or refute the leading hypothesis,
  * it must answer with claims that cite evidence ids; any claim citing an unknown id is stripped.
The LLM never gets a tool that writes anything.
"""
from __future__ import annotations

import json
import os
import re

MODEL = os.environ.get("RCA_MODEL", "claude-sonnet-4-5")
MAX_TOOL_CALLS = 6


def _tool_schema(tools):
    out = []
    for name, desc, params in tools.TOOL_SPECS:
        props = {k: {"type": "string"} for k in params}
        req = [k for k, v in params.items() if not v.endswith("?")]
        out.append({"name": name, "description": desc + " (read-only)", "input_schema": {"type": "object", "properties": props, "required": req}})
    return out


def review(agent, report) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return "_LLM review skipped: set ANTHROPIC_API_KEY to enable the Claude reviewer._"
    try:
        import anthropic
    except ImportError:
        return "_LLM review skipped: pip install anthropic_"
    client = anthropic.Anthropic(api_key=key)
    tools = agent.tools
    ledger = agent.ledger
    brief = {"alert": report["alert"], "triage": {k: v for k, v in report["triage"].items() if k != "signal"},
             "diagnosis": report["diagnosis"], "evidence": ledger.to_list()}
    system = ("You are a senior SRE reviewing an automated root-cause analysis of a data-platform incident. "
              "You are READ-ONLY. Use tools only to confirm or refute the leading hypothesis. "
              "Every factual sentence in your final answer must end with citations like [E03] or [C012] referring to "
              "evidence ids or tool-call ids you were given or retrieved. If evidence is weak, say exactly what is missing. "
              "Final answer: 1) verdict on the diagnosis (agree/disagree), 2) causal chain, 3) confidence, 4) gaps.")
    msgs = [{"role": "user", "content": "Investigation so far:\n" + json.dumps(brief, default=str)[:60000]}]
    calls = 0
    for _ in range(MAX_TOOL_CALLS + 2):
        resp = client.messages.create(model=MODEL, max_tokens=1500, system=system, tools=_tool_schema(tools), messages=msgs)
        if resp.stop_reason != "tool_use" or calls >= MAX_TOOL_CALLS:
            text = "".join(b.text for b in resp.content if b.type == "text")
            return _validate(text, ledger, agent.audit)
        msgs.append({"role": "assistant", "content": resp.content})
        results = []
        for b in resp.content:
            if b.type == "tool_use":
                calls += 1
                fn = getattr(tools, b.name, None)
                try:
                    out = fn(**{k: v for k, v in b.input.items() if v}) if fn else {"error": "unknown tool"}
                    payload = json.dumps({"call_id": tools.last_call, "result": out}, default=str)[:8000]
                except Exception as e:   # includes ReadOnlyViolation
                    payload = json.dumps({"error": str(e)})
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": payload})
        msgs.append({"role": "user", "content": results})
    return "_LLM review ended without a final answer._"


def _validate(text, ledger, audit) -> str:
    """Drop sentences that cite ids which do not exist (no unsupported claims)."""
    valid = set(ledger.items) | {c["call_id"] for c in audit.calls}
    kept, dropped = [], 0
    for sent in re.split(r"(?<=[.!?])\s+", text):
        ids = re.findall(r"\[(E\d+|C\d+)\]", sent)
        if ids and not all(i in valid for i in ids):
            dropped += 1
            continue
        kept.append(sent)
    note = f"\n\n_(citation validator removed {dropped} sentence(s) with unresolvable evidence ids)_" if dropped else ""
    return " ".join(kept) + note
