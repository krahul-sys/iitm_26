/* Lets the console page work without Python: it replays investigations recorded from the real agent (see record_runs.py).
   RUNS and STRESS come from runs.js. Decisions made here stay on this page. */
"use strict";
window.RECORDED = {
  api() {
    const { RUNS, STRESS } = window, blob = (text) => URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" })), keys = Object.keys(RUNS);
    const need = (ok, message) => { if (!ok) throw new Error(message); };
    return {
      options: async () => ({ recorded: true, sources: [], llm: null, scenarios: keys.map((id) => ({ id, name: RUNS[id].name })) }),
      start: async (body) => { const id = RUNS[body.scenario] ? body.scenario : keys[Math.floor(Math.random() * keys.length)]; return { id, map: RUNS[id].map, options: body }; },
      rework: async () => { throw new Error("This page replays recorded runs, so the agent cannot look again here. Start it on your computer to try that."); },
      series: async (id, asset, metric) => { const all = RUNS[id].series[asset] || {}, names = Object.keys(all), m = all[metric] ? metric : names[0]; return { asset, metric: m, metrics: names, points: all[m] || [] }; },
      decide: async (id, body) => {
        need(body.by.trim(), "A decision needs the name of the person who made it");
        need(!/sherlock|\bagent\b|\bbot\b/i.test(body.by), "The agent cannot approve its own work; a person has to decide");
        need(body.decision === "approve" || body.comment.trim(), "Please say why, so the next person (or the agent) knows what to do differently");
        const options = Object.fromEntries(Object.entries(body.decision === "approve" ? body.options : {}).map(([f, o]) => [f, { option: o }]));
        return { decision: body.decision, options, decided_by: body.by.trim(), decided_at: new Date().toISOString().slice(0, 19) + "Z", carried_out: false };
      },
      answer: async (id) => RUNS[id].answer,
      file: (id, name) => blob(name === "approval_package.json" ? JSON.stringify(RUNS[id].package, null, 2) : name === "reasoning_trace.jsonl" ? RUNS[id].events.map((e) => JSON.stringify(e)).join("\n") : RUNS[id].files[name]),
      follow(id, on) { RUNS[id].events.forEach(on.step); on.package({ package: RUNS[id].package, seconds: RUNS[id].seconds }); },
      stress(start, on) { STRESS.forEach((r, i) => setTimeout(() => (r.total ? on.total(r) : on.row(r)), 320 * (i + 1))); },
    };
  },
};
