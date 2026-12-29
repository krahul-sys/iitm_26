"""Reasoning trace: every thought, lookup, clue and decision, in order.

The same stream of events is saved as `trace.jsonl` (for machines), `trace.md` (for people) and shown live
in the demo console, so what you watch is exactly what is on record.
"""
from __future__ import annotations

import json
import time


class Trace:
    def __init__(self, on_event=None, echo=False):
        self.events: list[dict] = []
        self.on_event, self.echo = on_event, echo
        self._t0 = time.perf_counter()

    def add(self, kind: str, stage: str, text: str = "", **data) -> dict:
        """kind: stage | thought | call | evidence | hypothesis | decision | security | gate"""
        e = {"seq": len(self.events) + 1, "ms": round((time.perf_counter() - self._t0) * 1000, 1), "stage": stage, "kind": kind}
        if text:
            e["text"] = text
        e.update({k: v for k, v in data.items() if v is not None})
        self.events.append(e)
        if self.echo and kind != "call":
            mark = {"stage": "==", "thought": "..", "evidence": " +", "hypothesis": " ?", "decision": "=>", "security": " !", "gate": "##"}[kind]
            print(f"  {mark} {text}")
        if self.on_event:
            self.on_event(e)
        return e

    def jsonl(self) -> str:
        return "\n".join(json.dumps(e, ensure_ascii=False, default=str) for e in self.events) + "\n"

    def markdown(self, title: str) -> str:
        out = [f"# Reasoning trace: {title}", "",
               "Every step the agent took, in order. `C###` is a read-only lookup, `E##` is a piece of evidence taken from it.", ""]
        for e in self.events:
            text = str(e.get("text", "")).replace("\n", " ")
            if e["kind"] == "stage":
                out += ["", f"## {text}", ""]
            elif e["kind"] == "call":
                args = ", ".join(f"{k}={v}" for k, v in e.get("args", {}).items() if v is not None)
                result = e["unavailable"] if e.get("unavailable") else f"{e['rows']} rows"
                out.append(f"- `{e['id']}` {e['tool']}({args}) → {result}")
            elif e["kind"] == "evidence":
                out.append(f"- **{e['id']}** ({e['weight']:+.1f} for {e['hypothesis']}, from {', '.join(e['calls'])}): {text}"
                           if e.get("hypothesis") else f"- **{e['id']}** (from {', '.join(e['calls'])}): {text}")
            else:
                label = {"thought": "Thinking", "hypothesis": "Hypothesis", "decision": "Decision", "security": "Security", "gate": "Gate"}[e["kind"]]
                out.append(f"- *{label}:* {text}")
        return "\n".join(out) + "\n"
