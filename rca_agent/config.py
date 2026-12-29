"""Every threshold, weight and limit the agent uses, in one place.

`fingerprint()` hashes these values. The hash is stamped into every approval package and reasoning
trace, so anyone can tell which settings produced a result and reproduce it.
"""
from __future__ import annotations

import hashlib
import json

VERSION = "2.0.0"

DETECT = {
    "z_threshold": 4.0,          # robust z-score that counts as anomalous
    "evaluation_hours": 48,      # how far back we look for the start of an anomaly
    "min_reference_points": 3,   # fewer same-hour, same-day-type points than this -> use all days
    "relative_floor": 0.07,      # noise is never assumed to be below 7% of the normal level
    "floors": {                  # absolute noise floors per metric family (stops MAD = 0 blow-ups)
        "row_count": 5.0, "freshness_min": 30.0, "null_rate": 0.01, "duplicate_rate": 0.01,
        "job_duration_s": 60.0, "error_count": 0.6, "api_latency_ms": 60.0, "api_error_rate": 0.03,
        "query_error_rate": 0.02, "backlog_messages": 500.0,
    },
    "default_floor": 0.01,
}

DIAGNOSE = {
    "temperature": 0.7,              # how strongly clues move the probability (fitted on tuning seeds, see docs)
    "unexplained_prior": 0.06,       # "none of the playbooks" always competes as its own hypothesis
    "same_system_discount": 0.5,     # 2nd, 3rd... clue from the same system counts half: they are not independent
    "prior_ratio_cap": 3.0,          # history can never favour one class by more than 3:1
    "max_confidence": 0.97,          # never claims certainty
    "single_system_cap": 0.75,       # HIGH needs at least two independent systems that agree
    "no_trigger_cap": 0.79,          # no change event found -> never HIGH
    "missing_source_penalty": 0.05,  # per data source that could not be read
    "reviewer_disagrees_cap": 0.60,  # the optional LLM reviewer can lower confidence, never raise it
    "high": 0.80,
    "medium": 0.55,
    "change_window_before_h": 12,
    "commit_window_before_h": 24,
    "window_after_h": 1,
}

BUDGET = {
    "max_tool_calls": 900,       # hard stop for one investigation
    "max_seconds": 90,
    "call_timeout_s": 5.0,       # a slow query is cancelled and reported as missing evidence
    "max_rows": 20000,
    "max_log_lines": 200,
}

LEADS = {                        # what an engineer gets when nothing explains the failure (see leads.py)
    "days_before": 14,           # a line is new if it was never there in this time
    "share_of_hours": 0.3,       # ... and is there in at least this share of the hours since
    "look_closer_at": 6,
    "min_words_length": 8,
    "max": 3,
}

REVIEWER = {                     # the optional language model
    "max_tool_calls": 6,         # lookups while it checks a diagnosis
    "max_tool_calls_leads": 8,   # lookups while it searches for leads
    "max_output_tokens": 4000,   # includes what the model thinks before it answers
    "temperature": 0,            # sent to providers that support it and do not advise against it
    "seed": 7,
    "timeout_s": 90,
    "max_wait_s": 65,            # longest pause when the service asks us to slow down
    "max_lookup_chars": 2500,    # how much of one lookup the model gets to see
}


REMEDY = {                       # planning assumptions, shown as estimates in the package
    "minutes": {"config": 10, "credential": 30, "permission": 15, "commit": 20, "schema": 30, "quota": 30, "quarantine": 45, "contain": 10, "alert_rule": 10},
    "parallel_reruns": 4,        # hours re-run side by side during a reload
    "rows_tolerance": 0.15,      # a reloaded table must be within 15% of its normal total
    "one_hour_tolerance": 0.25,  # a trial run of one hour, or a gap of up to three hours, may vary a little more
    "bad_value_limit": 0.01,     # at most 1% empty or duplicate values after the fix
    "freshness_limit_min": 120,
    "api_error_limit": 0.03,
    "quota_headroom": 0.25,      # share of the quota that must be free before a reload starts
}


def snapshot() -> dict:
    return {"version": VERSION, "detect": DETECT, "diagnose": DIAGNOSE, "remedy": REMEDY, "budget": BUDGET, "leads": LEADS, "reviewer": REVIEWER}


def fingerprint() -> str:
    return hashlib.sha256(json.dumps(snapshot(), sort_keys=True).encode()).hexdigest()[:12]
