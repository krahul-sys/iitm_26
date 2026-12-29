"""Optional language model, with two jobs.

The agent works without it, and every number in docs/BENCHMARK.md was produced without it. When switched on, the model

* checks every diagnosis. It can lower the confidence. It cannot raise it, change the diagnosis or touch the recommendation;
* searches for leads when no playbook explains the failure. A lead stays a lead: the diagnosis remains "not explained".

In both jobs it sees what the agent saw: masked evidence, fenced off as data (see untrusted.py). It can make a few lookups
of its own with the same read-only tools. And it has to prove what it says: reasons that cite something that does not
exist, and leads whose quote is not in the data they cite, are deleted before anyone reads them.

It speaks to the Anthropic API and to every service with an OpenAI-style chat endpoint (Gemini, Groq, OpenAI,
Ollama, vLLM...). Standard library only. The key is read from the environment and never stored or printed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

from .config import DIAGNOSE, REVIEWER
from .tools import BudgetExceeded, Toolbox
from .untrusted import looks_like_instruction, new_marker, wrap

# name -> (base URL, default model, where to look for the key besides RCA_LLM_API_KEY)
# The default for Gemini is the model with the most free requests a day (about 500 at the end of 2026; about 20 for gemini-3.8-flash).
PROVIDERS = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.5-flash-lite", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "GROQ_API_KEY"),
    "anthropic": ("https://api.anthropic.com", "claude-sonnet-5-6", "ANTHROPIC_API_KEY"),
    "openai": ("https://api.openai.com/v1", None, "OPENAI_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None, None),
    "custom": (None, None, None),
}
PROMPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")
ANSWER_NOW = "No more lookups. Give your answer now, as the JSON object described above and nothing else."


class LLMError(RuntimeError):
    """The model could not be used. The message is safe to show: it never contains the key."""


class UsedUp(LLMError):
    """The daily limit of the service is reached. Waiting a minute does not help."""


class Client:
    """One chat endpoint. Counts calls and tokens."""

    def __init__(self, provider: str, model: str | None = None, key: str | None = None, base_url: str | None = None):
        if provider not in PROVIDERS:
            raise LLMError(f"unknown provider {provider!r}; choose one of {', '.join(PROVIDERS)}")
        base, default, key_name = PROVIDERS[provider]
        self.provider, self.model, self.base = provider, model or default, (base_url or base or "").rstrip("/")
        self._key = key or os.environ.get("RCA_LLM_API_KEY") or (os.environ.get(key_name) if key_name else None)
        if not self.base:
            raise LLMError("set RCA_LLM_BASE_URL to the address of the model server")
        if not self.model:
            raise LLMError(f"set RCA_LLM_MODEL to the model to use with {provider}")
        if key_name and not self._key:
            raise LLMError(f"no API key: set {key_name} or RCA_LLM_API_KEY in this terminal (never put it in a file you commit)")
        self.optional = {"temperature": REVIEWER["temperature"], "seed": REVIEWER["seed"]}
        if provider == "anthropic":
            self.optional.pop("seed")                                      # not offered there
        if provider == "gemini":
            self.optional = {"seed": REVIEWER["seed"], "reasoning_effort": "low"}      # Google advises against changing the temperature of these models
        self.pause, self._last = 0.0, 0.0                                  # seconds between two requests, for services with a limit per minute
        self.limit_name = "max_tokens"
        self.calls = self.input_tokens = self.output_tokens = 0

    @classmethod
    def from_env(cls) -> "Client":
        env = os.environ.get
        provider = env("RCA_LLM_PROVIDER") or next((p for p, (_, _, k) in PROVIDERS.items() if k and env(k)), None)
        if not provider:
            raise LLMError("no model configured: set RCA_LLM_PROVIDER (gemini, groq, anthropic, openai, ollama or custom) and its API key")
        return cls(provider.lower(), env("RCA_LLM_MODEL"), None, env("RCA_LLM_BASE_URL"))

    # -- one request
    def _post(self, path: str, body: dict) -> dict:
        headers = {"content-type": "application/json", "user-agent": "sherlock-rca"}
        if self.provider == "anthropic":
            headers.update({"x-api-key": self._key, "anthropic-version": "2023-06-01"})
        elif self._key:
            headers["authorization"] = f"Bearer {self._key}"
        for attempt in range(8):
            time.sleep(max(0.0, self._last + self.pause - time.monotonic()) if self.pause else 0.0)
            self._last = time.monotonic()
            sent = {**body, self.limit_name: REVIEWER["max_output_tokens"], **self.optional}
            request = urllib.request.Request(self.base + path, json.dumps(sent).encode("utf-8"), headers)
            try:
                with urllib.request.urlopen(request, timeout=REVIEWER["timeout_s"]) as r:
                    self.calls += 1
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")[:8000]
                if e.code == 400 and self._drop_what_it_rejects(text):
                    continue                                               # some models do not accept every setting
                if e.code == 429 and re.search(r"per.?day|daily", text, re.I):
                    raise UsedUp(f"the daily limit of {self.model} is used up; go on tomorrow, or choose another model with RCA_LLM_MODEL") from None
                if e.code in (429, 500, 502, 503, 529) and attempt < 5:
                    asked = re.search(r'retry-?_?(?:delay|after)"?\s*:?\s*"?(\d+(?:\.\d+)?)', f"retry-after: {e.headers.get('retry-after') or ''}\n{text}", re.I)
                    time.sleep(min(float(asked[1]) + (0.5 if float(asked[1]) else 0) if asked else 2.0 ** attempt, REVIEWER["max_wait_s"]))
                    continue
                raise LLMError(f"{self.provider} answered HTTP {e.code}: {self._clean(text)[:200]}") from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                raise LLMError(f"{self.provider} could not be reached: {self._clean(str(getattr(e, 'reason', e)))[:200]}") from None
        raise LLMError(f"{self.provider} kept refusing the request")

    def _drop_what_it_rejects(self, text: str) -> bool:
        for name in list(self.optional):
            if name in text:
                del self.optional[name]
                return True
        if "max_completion_tokens" in text and self.limit_name == "max_tokens":
            self.limit_name = "max_completion_tokens"
            return True
        return False

    def _clean(self, text: str) -> str:
        text = re.sub(r"\s+", " ", text)
        return text.replace(self._key, "[key]") if self._key else text

    # -- a conversation with tools. Both API styles are reduced to: text, [(id, name, arguments)]
    def start(self, system: str, user: str):
        self.system = system
        self.messages = [{"role": "user", "content": user}] if self.provider == "anthropic" else [{"role": "system", "content": system}, {"role": "user", "content": user}]

    def ask(self, tools: dict) -> tuple[str, list]:
        if self.provider == "anthropic":
            body = {"model": self.model, "system": self.system, "messages": self.messages}
            if tools:
                body["tools"] = [{"name": n, "description": d, "input_schema": _schema(a)} for n, (d, a) in tools.items()]
            reply = self._post("/v1/messages", body)
            self._count(reply, "input_tokens", "output_tokens")
            blocks = reply.get("content") or []
            self.messages.append({"role": "assistant", "content": blocks})
            return "".join(b.get("text", "") for b in blocks if b.get("type") == "text"), [(b["id"], b["name"], b.get("input") or {}) for b in blocks if b.get("type") == "tool_use"]
        body = {"model": self.model, "messages": self.messages}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": n, "description": d, **({"parameters": _schema(a)} if a else {})}} for n, (d, a) in tools.items()]
        reply = self._post("/chat/completions", body)
        self._count(reply, "prompt_tokens", "completion_tokens")
        message = (reply.get("choices") or [{}])[0].get("message") or {}
        self.messages.append(message)                                      # as received: some services add fields they want back
        calls = []
        for c in message.get("tool_calls") or []:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append((c.get("id"), c["function"]["name"], args if isinstance(args, dict) else {}))
        return message.get("content") or "", calls

    def tool_results(self, results: list[tuple[str, str]], then: str = ""):
        if self.provider == "anthropic":
            content = [{"type": "tool_result", "tool_use_id": i, "content": text} for i, text in results]
            self.messages.append({"role": "user", "content": content + ([{"type": "text", "text": then}] if then else [])})
        else:
            self.messages += [{"role": "tool", "tool_call_id": i, "content": text} for i, text in results]
            if then:
                self.messages.append({"role": "user", "content": then})

    def say(self, text: str):
        self.messages.append({"role": "user", "content": text})

    def _count(self, reply, a, b):
        usage = reply.get("usage") or {}
        self.input_tokens += int(usage.get(a) or 0) + int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
        self.output_tokens += int(usage.get(b) or 0)


def _schema(args: dict) -> dict:
    return {"type": "object", "properties": {k: {"type": "string"} for k in args}, "required": [k for k, required in args.items() if required]}


class Source(list):
    """Points the evidence ledger to a lookup the model made."""

    def __init__(self, call_id, system):
        super().__init__()
        self.call_id, self.system = call_id, system


class Reviewer:
    """Gives the model its two jobs and applies the few things it is allowed to add."""

    def __init__(self, client: Client | None = None):
        self.client = client or Client.from_env()
        self.lookups, self.errors, self.verdicts, self.leads = 0, [], [], []
        self.prompts = {}
        for name in ("reviewer", "detective"):
            with open(os.path.join(PROMPTS, name + ".md"), encoding="utf-8") as f:
                self.prompts[name] = f.read()

    def usage(self) -> dict:
        c = self.client
        return {"provider": c.provider, "model": c.model, "calls": c.calls, "input_tokens": c.input_tokens, "output_tokens": c.output_tokens, "lookups_by_model": self.lookups,
                "settings": {c.limit_name: REVIEWER["max_output_tokens"], **c.optional},
                "prompt": "; ".join(f"prompts/{n}.md sha256 {hashlib.sha256(p.encode()).hexdigest()[:12]}" for n, p in self.prompts.items()),
                "verdicts": self.verdicts, "leads": self.leads, "errors": self.errors}

    # -- called by the agent after each diagnosis
    def review(self, agent, case, fault, diagnosis, found, fid):
        searching = diagnosis["failure_class"] == "unknown"
        agent._think(f"Asking {self.client.model} to search for leads. Whatever it finds, the diagnosis stays \"not explained\"." if searching else
                     f"Asking {self.client.model} for a second opinion. It can lower the confidence, but not raise it.", fault=fid)
        try:
            if searching:
                self._add_leads(agent, fault, diagnosis, self._conversation(agent, "detective", _search_brief(agent, case, fault, diagnosis, found), _parse_leads), fid)
            else:
                self._apply(agent, diagnosis, self._conversation(agent, "reviewer", _brief(agent, case, fault, diagnosis, found), _parse), fid)
        except LLMError as e:
            self.errors.append(str(e))
            agent._think(f"No answer from the model: {e}. Carrying on without it.", fault=fid)

    def _conversation(self, agent, job, brief, parse) -> dict:
        limit = REVIEWER["max_tool_calls_leads" if job == "detective" else "max_tool_calls"]
        marker = new_marker()
        self.client.start(self.prompts[job].replace("{max_lookups}", str(limit)).replace("…", marker), wrap(brief, marker))
        used = 0
        for _ in range(limit + 3):
            left = limit - used
            with agent.guard.network():                                    # the only moment the network is open
                text, calls = self.client.ask(Toolbox.SPECS if left > 0 else {})
            if not calls or left <= 0:
                answer = parse(text)
                if answer:
                    return answer
                if left <= 0 and calls:
                    raise LLMError("the model kept asking for lookups instead of answering")
                self.client.say(ANSWER_NOW)
                used = limit
                continue
            results = []
            for i, (cid, name, args) in enumerate(calls):
                if i >= left:
                    results.append((cid, "Not done: the limit for lookups is reached."))
                    continue
                used += 1
                self.lookups += 1
                results.append((cid, self._lookup(agent, name, args, marker)))
            self.client.tool_results(results, ANSWER_NOW if used >= limit else "")
        raise LLMError("the model gave no usable answer")

    def _lookup(self, agent, name, args, marker) -> str:
        if name not in Toolbox.SPECS:
            return f"There is no lookup called {name}."
        known = {k: str(v) for k, v in args.items() if k in Toolbox.SPECS[name][1] and v not in (None, "")}
        lacking = [k for k, required in Toolbox.SPECS[name][1].items() if required and k not in known]
        if lacking:
            return f"Missing: {', '.join(lacking)}."
        try:
            rows = getattr(agent.tools, name)(**known)
        except (BudgetExceeded, re.error, ValueError, TypeError) as e:
            return f"That lookup did not work: {type(e).__name__}."
        text = "\n".join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, default=str) for r in (rows if len(rows) <= 30 else [*rows[:15], f"... {len(rows) - 30} more ...", *rows[-15:]]))
        return f"{rows.call_id}: {len(rows)} rows\n" + wrap(text[:REVIEWER["max_lookup_chars"]] or (rows.unavailable or "nothing found"), marker)

    # -- job 1: check a diagnosis
    def _apply(self, agent, diagnosis, answer, fid):
        reasons, dropped = self._proven(agent, answer)
        verdict = answer["verdict"]
        if verdict == "disagree" and not reasons:                          # disagreeing without proof counts for nothing
            verdict = "unsure"
        for m in answer["missing"][:3]:
            text = agent.tools.masker.text(str(m).strip()[:200])
            if text and text not in diagnosis["missing_evidence"]:
                diagnosis["missing_evidence"].append(text)
        before = diagnosis["confidence"]
        if verdict == "disagree" and before > DIAGNOSE["reviewer_disagrees_cap"]:
            diagnosis["confidence"] = DIAGNOSE["reviewer_disagrees_cap"]
            diagnosis["confidence_level"] = "MEDIUM" if diagnosis["confidence"] >= DIAGNOSE["medium"] else "LOW"
            diagnosis["confidence_limits"].append("the language model disagrees, see its second opinion")
        words = {"agree": "agrees with this diagnosis", "disagree": "does not agree with this diagnosis", "unsure": "is not sure about this diagnosis"}[verdict]
        note = f" ({dropped} reason{'s' if dropped != 1 else ''} without a valid citation {'were' if dropped != 1 else 'was'} deleted)" if dropped else ""
        diagnosis["second_opinion"] = {"model": self.client.model, "verdict": verdict, "reasons": reasons, "deleted_reasons": dropped, "confidence_before": before, "confidence_after": diagnosis["confidence"],
                                       "text": f"{self.client.model} {words}{note}." + "".join(f"\n- {r}" for r in reasons)}
        self.verdicts.append({"fault": fid, "verdict": verdict})
        agent.trace.add("decision", "diagnose", f"SECOND OPINION: {self.client.model} {words}{note}. {' '.join(reasons)}"
                        + (f" Confidence lowered from {before:.0%} to {diagnosis['confidence']:.0%}." if diagnosis["confidence"] < before else ""), fault=fid, verdict=verdict)

    def _proven(self, agent, answer) -> tuple[list[str], int]:
        """The reasons whose citations exist, and how many were deleted."""
        known, reasons, dropped = set(agent.ledger.items) | set(agent.tools.audit.results), [], 0
        for r in answer["reasons"][:4]:
            cites = _ids(r.get("cites"))
            if r.get("text") and cites and all(c in known for c in cites):
                reasons.append(f"{agent.tools.masker.text(str(r['text']).strip()[:300])} [{', '.join(cites)}]")
            else:
                dropped += 1
        return reasons, dropped

    # -- job 2: search for leads
    def _add_leads(self, agent, fault, diagnosis, answer, fid):
        kept, dropped, mask = [], 0, agent.tools.masker.text
        for lead in answer["leads"][:3]:
            quote, cites = " ".join(str(lead.get("quote") or "").split()).strip("\"\u201c\u201d\u2018\u2019.\u2026 ")[:200], _ids(lead.get("cites"))
            if lead.get("what") and self._is_in_the_data(agent, quote, cites) and not looks_like_instruction(f"{lead.get('what')} {lead.get('check')}"):
                calls = [Source(c, next(x["system"] for x in agent.tools.audit.calls if x["id"] == c)) for c in dict.fromkeys(c for i in cites for c in ([i] if i in agent.tools.audit.results else agent.ledger.items[i].calls))]
                clue = agent.ledger.add("diagnose", calls, f"Lead from {self.client.model}, not confirmed: \"{quote}\"", quotes=[] if set(quote) & set('"\\') else [quote])
                cites = [clue.id, *(c for c in cites if c != clue.id)]
                kept.append({"what": mask(str(lead["what"]).strip()[:400]), "where": mask(str(lead.get("where") or fault.job or fault.table).strip()[:120]), "quote": quote, "cites": cites,
                             "check": mask(str(lead.get("check") or "Ask the owner of the job.").strip()[:300]), "found_by": self.client.model})
            else:
                dropped += 1
        diagnosis["leads"] = kept + diagnosis.get("leads", [])
        self.leads.append({"fault": fid, "kept": len(kept), "deleted": dropped})
        note = f" {dropped} more {'were' if dropped != 1 else 'was'} deleted, because the quote is not in the data." if dropped else ""
        agent.trace.add("decision", "diagnose", (f"LEAD{'S' if len(kept) > 1 else ''} from {self.client.model}, not confirmed: " + " ".join(f"{x['what']} [{', '.join(x['cites'][:3])}]" for x in kept) if kept else
                                                 f"{self.client.model} found no lead that it could prove.") + note, fault=fid, verdict="leads")

    @staticmethod
    def _is_in_the_data(agent, quote, cites) -> bool:
        """A lead counts only if its quote really is in one of the lookups it cites."""
        audit, items = agent.tools.audit.results, agent.ledger.items
        if len(quote) < 8 or not cites or not all(c in audit or c in items for c in cites):
            return False
        squeeze = lambda s: re.sub(r"\s+", " ", s)                                                                 # noqa: E731
        calls = {c for i in cites for c in ([i] if i in audit else items[i].calls)}
        needles = {squeeze(quote), squeeze(json.dumps(quote, ensure_ascii=False)[1:-1])}          # inside a record, and inside a line of text
        return any(n in squeeze(audit[c]) for c in calls for n in needles)


def _ids(value) -> list[str]:
    return [str(c).strip("[] ") for c in value if str(c).strip("[] ")] if isinstance(value, list) else []


def _search_brief(agent, case, fault, diagnosis, found) -> str:
    """What the model gets when it is asked for leads: where the trouble starts, what is wrong, and what has been ruled out."""
    a, items, line = case.alert, agent.ledger.items, case.lineage
    odd = [f"{n}: {found_there.describe()}" for n in [fault.table, *line.parents(fault.table), *line.children(fault.table)] for found_there in case.anomalies.get(n, [])[:2]]
    near = [f"{n} (job {line.meta(n).get('job') or 'none'}, {'abnormal' if n in case.anomalies else 'normal'})" for n in [*line.parents(fault.table), *line.children(fault.table)]]
    out = [f"ALERT {a['alert_id']} at {a['ts']}: {a['asset']}.{a['metric']} {a['condition']}", f"DATA UP TO {case.as_of}",
           f"TROUBLE STARTS at {fault.table} (job {fault.job}{', source ' + fault.source if fault.source else ''}) at {fault.onset}", "",
           "WHAT IS ABNORMAL:", *(odd[:6] or ["see the alert"]), "", f"NEXT TO IT: {'; '.join(near[:8]) or 'nothing'}", "", "NEW IN THE LOG, not understood:"]
    out += [f"{x['cites'][0]}, {x['cites'][1]}: \"{x['quote']}\"" for x in diagnosis.get("leads", [])] or ["nothing"]
    out += ["", "TESTED, DOES NOT FIT:"] + [f"{h.playbook.replace('_', ' ')}: {(h.against[0].text if h.against else 'no clue for it')[:140]}" for h in found]
    return "\n".join(out)


def _brief(agent, case, fault, diagnosis, found) -> str:
    """What the model is told, kept short so that it also fits the free tiers."""
    a, items = case.alert, agent.ledger.items
    line = lambda i: f"{i} [{items[i].system}, {items[i].weight:+.1f}] {items[i].text[:260]}"                      # noqa: E731
    path = " -> ".join(case.lineage.path(fault.table, a["asset"]))
    out = [f"ALERT {a['alert_id']} at {a['ts']}: {a['asset']}.{a['metric']} {a['condition']}", f"DATA UP TO {case.as_of}",
           f"TROUBLE STARTS at {fault.table} (job {fault.job}{', source ' + fault.source if fault.source else ''}) at {fault.onset}. Path to the alert: {path}", "",
           f"CONCLUSION: {diagnosis['root_cause']}", f"CONFIDENCE: {diagnosis['confidence']:.0%}", "FOR:", *[line(i) for i in diagnosis["evidence"][:8]],
           "AGAINST:", *([line(i) for i in diagnosis["contradicting_evidence"][:4]] or ["nothing found"]), "", "OTHER EXPLANATIONS TESTED:"]
    for h in [h for h in found if h.playbook != diagnosis["playbook"]][:4]:
        out.append(f"{h.playbook.replace('_', ' ')} ({h.probability:.1%}): " + "; ".join(line(e.id)[:200] for e in (h.against or h.supporting)[:1]))
    return "\n".join(out + ["", f"NOT KNOWN: {'; '.join(diagnosis['missing_evidence'][:4]) or 'nothing listed'}"])


def _parse(text: str) -> dict | None:
    """The first JSON object with a verdict in it, however the model wrapped it."""
    for start in (m.start() for m in re.finditer(r"\{", text or "")):
        try:
            data, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(data, dict) and str(data.get("verdict", "")).lower() in ("agree", "disagree", "unsure"):
            reasons = [r for r in data.get("reasons") or [] if isinstance(r, dict)] if isinstance(data.get("reasons"), list) else []
            missing = [m for m in data.get("missing") or [] if isinstance(m, str)] if isinstance(data.get("missing"), list) else []
            return {"verdict": str(data["verdict"]).lower(), "reasons": reasons, "missing": missing}
    return None


def _parse_leads(text: str) -> dict | None:
    """The first JSON object with a list of leads in it. An empty list is an answer."""
    for start in (m.start() for m in re.finditer(r"\{", text or "")):
        try:
            data, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("leads"), list):
            return {"leads": [x for x in data["leads"] if isinstance(x, dict)]}
    return None


def check(client: Client | None = None) -> str:
    """One tiny request, to see that the key and the model work."""
    c = client or Client.from_env()
    c.start("Answer with one word.", "Reply with the word ready.")
    text, _ = c.ask({})
    return f"{c.provider} / {c.model} answered \"{text.strip()[:40]}\" ({c.input_tokens} tokens in, {c.output_tokens} out). Add --llm to a run to use it."
