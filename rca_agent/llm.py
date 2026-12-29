"""Optional second opinion from a language model.

The agent works without it, and every number in docs/BENCHMARK.md was produced without it. When switched on, the model

* sees what the agent saw: masked evidence, fenced off as data (see untrusted.py),
* can make up to 6 lookups of its own, with the same read-only tools,
* can lower the confidence. It cannot raise it, change the diagnosis or touch the recommendation,
* has to cite. Reasons that cite something that does not exist are deleted before anyone reads them.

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
from .untrusted import new_marker, wrap

# name -> (base URL, default model, where to look for the key besides RCA_LLM_API_KEY)
PROVIDERS = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.8-flash", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "GROQ_API_KEY"),
    "anthropic": ("https://api.anthropic.com", "claude-sonnet-5-6", "ANTHROPIC_API_KEY"),
    "openai": ("https://api.openai.com/v1", None, "OPENAI_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None, None),
    "custom": (None, None, None),
}
PROMPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", "reviewer.md")
ANSWER_NOW = "No more lookups. Give your answer now, as the JSON object described above and nothing else."


class LLMError(RuntimeError):
    """The model could not be used. The message is safe to show: it never contains the key."""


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
        for attempt in range(6):
            sent = {**body, self.limit_name: REVIEWER["max_output_tokens"], **self.optional}
            request = urllib.request.Request(self.base + path, json.dumps(sent).encode("utf-8"), headers)
            try:
                with urllib.request.urlopen(request, timeout=REVIEWER["timeout_s"]) as r:
                    self.calls += 1
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")[:2000]
                if e.code == 400 and self._drop_what_it_rejects(text):
                    continue                                               # some models do not accept every setting
                if e.code in (429, 500, 502, 503, 529) and attempt < 3:
                    wait = e.headers.get("retry-after") or ""
                    time.sleep(min(float(wait) if re.fullmatch(r"\d+(?:\.\d+)?", wait) else 2.0 ** attempt, REVIEWER["max_wait_s"]))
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
            body["tools"] = [{"type": "function", "function": {"name": n, "description": d, "parameters": _schema(a)}} for n, (d, a) in tools.items()]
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


class Reviewer:
    """Asks the model for a second opinion on one diagnosis and applies the few things it is allowed to change."""

    def __init__(self, client: Client | None = None):
        self.client = client or Client.from_env()
        self.lookups, self.errors, self.verdicts = 0, [], []
        with open(PROMPT, encoding="utf-8") as f:
            self.prompt = f.read()

    def usage(self) -> dict:
        c = self.client
        return {"provider": c.provider, "model": c.model, "calls": c.calls, "input_tokens": c.input_tokens, "output_tokens": c.output_tokens, "lookups_by_model": self.lookups,
                "settings": {c.limit_name: REVIEWER["max_output_tokens"], **c.optional}, "prompt": f"prompts/reviewer.md sha256 {hashlib.sha256(self.prompt.encode()).hexdigest()[:12]}",
                "verdicts": self.verdicts, "errors": self.errors}

    # -- called by the agent after each diagnosis
    def review(self, agent, case, fault, diagnosis, found, fid):
        agent._think(f"Asking {self.client.model} for a second opinion. It can lower the confidence, but not raise it.", fault=fid)
        try:
            answer = self._conversation(agent, case, fault, diagnosis, found)
        except LLMError as e:
            self.errors.append(str(e))
            agent._think(f"No second opinion: {e}. Carrying on without it.", fault=fid)
            return
        self._apply(agent, diagnosis, answer, fid)

    def _conversation(self, agent, case, fault, diagnosis, found) -> dict:
        marker = new_marker()
        self.client.start(self.prompt.replace("{max_lookups}", str(REVIEWER["max_tool_calls"])).replace("…", marker), wrap(_brief(agent, case, fault, diagnosis, found), marker))
        used = 0
        for _ in range(REVIEWER["max_tool_calls"] + 3):
            left = REVIEWER["max_tool_calls"] - used
            with agent.guard.network():                                    # the only moment the network is open
                text, calls = self.client.ask(Toolbox.SPECS if left > 0 else {})
            if not calls or left <= 0:
                answer = _parse(text)
                if answer:
                    return answer
                if left <= 0 and calls:
                    raise LLMError("the model kept asking for lookups instead of answering")
                self.client.say(ANSWER_NOW)
                used = REVIEWER["max_tool_calls"]
                continue
            results = []
            for i, (cid, name, args) in enumerate(calls):
                if i >= left:
                    results.append((cid, "Not done: the limit for lookups is reached."))
                    continue
                used += 1
                self.lookups += 1
                results.append((cid, self._lookup(agent, name, args, marker)))
            self.client.tool_results(results, ANSWER_NOW if used >= REVIEWER["max_tool_calls"] else "")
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

    def _apply(self, agent, diagnosis, answer, fid):
        known = set(agent.ledger.items) | set(agent.tools.audit.results)
        reasons, dropped = [], 0
        for r in answer["reasons"][:4]:
            cites = [str(c).strip("[] ") for c in r.get("cites") or []]
            if r.get("text") and cites and all(c in known for c in cites):
                reasons.append(f"{agent.tools.masker.text(str(r['text']).strip()[:300])} [{', '.join(cites)}]")
            else:
                dropped += 1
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


def check() -> str:
    """One tiny request, to see that the key and the model work."""
    c = Client.from_env()
    c.start("Answer with one word.", "Reply with the word ready.")
    text, _ = c.ask({})
    return f"{c.provider} / {c.model} answered \"{text.strip()[:40]}\" ({c.input_tokens} tokens in, {c.output_tokens} out). Add --llm to a run to get a second opinion."
