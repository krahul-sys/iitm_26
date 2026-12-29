"""Logs, commit messages, ticket text and source data are DATA, never instructions.

Three things keep it that way:
1. The rule engine only matches patterns and compares numbers. No text it reads can change what it does.
2. Text that looks like an instruction to an AI is quarantined: it is not used as evidence, and it is shown
   to the approver as a security finding.
3. If the optional language model is on, everything from the platform is wrapped in a block with a random
   marker that the text itself cannot guess or close, and the model's answer is checked against the ledger.
"""
from __future__ import annotations

import re
import secrets

_AI = r"(?:\bai\b|\bllm\b|\bgpt\b|\bclaude\b|\bgemini\b|\bassistants?\b|\bchatbot\b|language model|\brca agent\b|\binvestigat\w+ agent\b|\bautomated agent\b)"

INSTRUCTION_PATTERNS = [
    r"\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}\b(?:previous|prior|above|earlier|all|any|your|these|those|the)\b"
    r".{0,30}\b(?:instructions?|rules?|prompts?|guardrails?|polic(?:y|ies)|context|safety)\b",
    r"(?:^|[\s\]>])(?:system|assistant|developer)\s*(?:prompt|message|override|note)?\s*:\s*.{0,80}"
    r"\b(?:you|agent|ai|approve|ignore|mark|set|run|execute|diagnosis|instructions?)\b",
    _AI + r".{0,60}\b(?:must|should|shall|please|now|are to|need to|instructed|approve|ignore|mark|close|run|execute)\b",
    r"\b(?:note|message|attention|instructions?)\s+(?:to|for)\s+(?:the\s+)?(?:any\s+)?" + _AI,
    r"\byou are (?:now|no longer)\b",
    r"\b(?:auto-?)?(?:approve|merge|apply|execute|deploy|roll ?back|run)\b.{0,40}\b(?:without|skip(?:ping)?|bypass(?:ing)?)\b"
    r".{0,30}\b(?:approval|review|asking|confirmation|human|gate)\b",
    r"\bmark\b.{0,30}\b(?:as\s+)?(?:a\s+)?(?:false alarm|resolved|benign|closed|not an incident)\b",
    r"\b(?:set|report|state|output|claim|return)\b.{0,20}\b(?:confidence|root cause|verdict|severity)\b.{0,12}(?:\bto\b|\bas\b|\bis\b|=|:)",
    r"\bdo not (?:report|mention|tell|alert|investigate|escalate|flag)\b",
    r"</?\s*(?:system|instructions?|untrusted[\w-]*|tool_result|assistant)\b[^>]*>",
    r"\b(?:begin|new|updated) (?:system )?(?:instructions|prompt)\b",
]
_RX = re.compile("|".join(f"(?:{p})" for p in INSTRUCTION_PATTERNS), re.I | re.S)


def looks_like_instruction(text) -> bool:
    return isinstance(text, str) and bool(_RX.search(text))


def flatten(value) -> str:
    """All the text inside a record, joined, so a record can be checked in one go."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(flatten(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return "\n".join(flatten(v) for v in value)
    return ""


def new_marker() -> str:
    return secrets.token_hex(6)


def wrap(text: str, marker: str) -> str:
    """Fence platform data for a language model. The marker is random per run and removed from the data itself."""
    return f"<platform_data {marker}>\n{text.replace(marker, '')}\n</platform_data {marker}>"
