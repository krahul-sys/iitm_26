/* Sherlock-RCA console. No framework, no build step, nothing loaded from elsewhere.
   Text from the platform is only ever inserted as text, never as HTML. */
"use strict";

const $ = (id) => document.getElementById(id);
const make = (ns, tag, props, kids) => {
  const el = ns ? document.createElementNS(ns, tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value" && !ns) el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat(3).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
};
const h = (tag, props, ...kids) => make(null, tag, props, kids);
const s = (tag, props, ...kids) => make("http://www.w3.org/2000/svg", tag, props, kids);
const fill = (el, ...kids) => { el.replaceChildren(...kids.flat(3).filter((c) => c !== null && c !== undefined && c !== false)); return el; };

const MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
const clock = (ts) => ts ? ts.slice(11, 16) : "";
const day = (ts) => `${+ts.slice(8, 10)} ${MONTHS[+ts.slice(5, 7) - 1]}`;
const when = (ts) => /^\d{4}-/.test(ts || "") ? `${day(ts)} ${clock(ts)}` : ts;
const pct = (x) => `${Math.round(x * 100)}%`;
const nice = (t) => String(t ?? "").replace(/\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?Z/g, when);      // times as people write them; the files keep the exact form
const num = (x) => Number(x).toLocaleString("en-US");
const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many || one + "s"}`;
const signed = (w) => (w > 0 ? "+" : "\u2212") + Math.abs(w).toFixed(1);

const EXPLAIN = { job_out_of_resources: "Out of resources", job_not_scheduled: "Not scheduled", schema_change: "Schema change", access_denied: "Access denied", no_connection: "No connection",
  api_rate_limit: "Rate limit", partner_outage: "Partner outage", sql_defect: "SQL defect", code_defect: "Code defect", cloud_quota: "Cloud quota", cloud_incident: "Cloud outage",
  bad_source_data: "Bad source data", unexplained: "None of these" };
const explain = (name) => EXPLAIN[name] || name.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
const TOOLS = { alert: "the alert", lineage: "what feeds what", metric_names: "which metrics exist", metric_series: "hourly values", next_value: "whether the next value has arrived", job_runs: "run history",
  search_logs: "logs", changes: "change log", job_config: "job settings", commits: "commits", deployments: "deployments", schema_history: "schema versions", quota_usage: "cloud quotas",
  planned_events: "planned work", status_feed: "status pages", ticket: "ticket", past_incidents: "past incidents" };
const STAGES = [["detect", "Detect"], ["investigate", "Investigate"], ["diagnose", "Diagnose"], ["recommend", "Recommend"], ["approve", "Package"]];
const TICK = "M-4.2 .3 L-1.2 3.4 L4.4 -3", BANG = "M0 -4.6 V.8 M0 4.2 V4.4";

/* ------------------------------------------------------------------ talking to the server, or to recorded runs */
async function call(path, body) {
  const r = await fetch(path, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {});
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || "The console did not answer.");
  return data;
}
const live = {
  options: () => call("/api/options"),
  start: (body) => call("/api/runs", body),
  rework: (id, body) => call(`/api/runs/${id}/rework`, body),
  series: (id, asset, metric) => call(`/api/runs/${id}/series?asset=${encodeURIComponent(asset)}${metric ? `&metric=${encodeURIComponent(metric)}` : ""}`),
  decide: (id, body) => call(`/api/runs/${id}/decide`, body),
  answer: (id) => call(`/api/runs/${id}/answer`),
  file: (id, name) => `/api/runs/${id}/files/${name}`,
  follow(id, on) { listen(`/api/runs/${id}/events`, { step: on.step, package: on.package, failed: on.failed }, ["package", "failed"]); },
  stress: (start, on) => listen(`/api/stress?start=${start}`, on, ["total"]),
};
function listen(url, on, last) {
  const es = new EventSource(url);
  for (const [name, fn] of Object.entries(on)) es.addEventListener(name, (e) => { if (last.includes(name)) es.close(); fn(JSON.parse(e.data)); });
  es.onerror = () => { es.close(); (on.failed || (() => {}))({ error: "The connection to the console was lost. Is it still running in the terminal?" }); };
}
const api = window.RECORDED ? window.RECORDED.api(call) : live;

/* ------------------------------------------------------------------ state */
let run = null;                       // { id, map, states, view, queue, package, ... }
let faster = false, paused = false, timer = 0, seedShown = null;

async function begin(starter) {
  clearTimeout(timer);
  $("start").disabled = true;
  try {
    const r = await starter();
    run = { id: r.id, map: r.map, options: r.options, queue: [], skip: false, lookups: 0, scores: {}, chance: {}, faultTab: null, faults: [], states: {}, stage: null, done: null, package: null, record: null, answer: null, picked: {}, fault: 0 };
    paused = false;
    $("pause").textContent = "Pause";
    $("pause").disabled = $("skip").disabled = false;
    $("board").dataset.state = "running";
    $("package").hidden = true;
    fill($("log")); fill($("rank-tabs")); fill($("reading"));
    $("reading").classList.remove("end");
    showView("work");
    window.scrollTo({ top: 0 });
    drawMap(); drawRank(); drawGate();
    showSeries(run.map.alert.asset, run.map.alert.metric);
    const mine = run;
    api.follow(run.id, {
      step: (e) => { if (run === mine) { run.queue.push(e); play(); } },
      package: (e) => { if (run === mine) { run.queue.push({ kind: "package", ...e }); play(); } },
      failed: (e) => { if (run === mine) { run.queue.push({ kind: "failed", ...e }); play(); } },
    });
  } catch (e) {
    tell(e.message);
  } finally {
    $("start").disabled = false;
  }
}
const tell = (text) => { $("gate").dataset.state = "idle"; fill($("gate-text"), h("strong", {}, "That did not work. "), text); };

/* ------------------------------------------------------------------ playback: the agent is faster than anyone can read */
function pace(e) {
  const words = (e.text || "").length;
  const ms = { stage: 650, thought: Math.min(2300, 500 + words * 8), call: 26, hypothesis: 190, decision: Math.min(3800, 1300 + words * 9), security: 1100, gate: 500, package: 0, failed: 0,
    evidence: isMinor(e) ? 30 : Math.min(900, 260 + words * 3) }[e.kind] ?? 100;
  return run.skip ? 0 : faster ? ms * 0.3 : ms;
}
function play() {
  if (timer || paused || !run) return;
  const step = () => {
    timer = 0;
    if (paused || !run) return;
    let e, wait = 0;
    do {
      e = run.queue.shift();
      if (!e) return;
      show(e);
      wait += pace(e);
    } while (run.queue.length && wait < (run.skip ? 1 : 12));
    timer = setTimeout(step, wait);
  };
  timer = setTimeout(step, 0);
}
$("pause").onclick = () => { paused = !paused; $("pause").textContent = paused ? "Go on" : "Pause"; if (!paused) play(); };
$("faster").onclick = () => { faster = !faster; $("faster").setAttribute("aria-pressed", faster); };
$("skip").onclick = () => { if (run) { run.skip = true; paused = false; $("pause").textContent = "Pause"; clearTimeout(timer); timer = 0; play(); } };
$("every").onchange = () => $("log").classList.toggle("every", $("every").checked);

const isMinor = (e) => e.kind === "evidence" && !!e.hypothesis && e.weight < 1;
function show(e) {
  if (e.kind === "package") return finished(e);
  if (e.kind === "failed") { tell(e.error); $("pause").disabled = $("skip").disabled = true; return; }
  if (e.kind === "stage") { run.stage = e.stage; drawGate(); }
  if (e.kind === "call") return reading(e);
  if (e.normal) mark(e);
  if (e.kind === "hypothesis") return scored(e);
  if (e.ranking) decided(e);
  const item = {
    stage: () => h("li", { class: "stage" }, e.text),
    thought: () => h("li", {}, nice(e.text)),
    evidence: () => h("li", { class: `clue ${e.weight > 0 ? "for" : ""} ${isMinor(e) ? "minor" : ""}`, title: `${e.id}, from ${e.calls.join(", ")} (${e.system})` }, h("b", {}, e.weight ? signed(e.weight) : e.id), h("span", {}, nice(e.text))),
    decision: () => h("li", { class: "decision" }, nice(e.text)),
    security: () => h("li", { class: "security" }, h("strong", {}, "Hostile text in the data, not followed"), e.text.replace(/^.*?not followed: /, "")),
    gate: () => h("li", { class: "gate-note" }, e.text),
  }[e.kind]?.();
  if (!item) return;
  const log = $("log"), near = log.scrollHeight - log.scrollTop - log.clientHeight < 90;
  log.append(item);
  if (near) log.scrollTop = log.scrollHeight;
}
function reading(e) {
  run.lookups += 1;
  const a = e.args || {}, about = a.asset || a.job || a.service || a.path || a.id || "";
  $("reading").textContent = `Lookup ${run.lookups}: ${TOOLS[e.tool] || e.tool}${about ? ` of ${about}` : ""}${a.metric ? `, ${a.metric}` : ""} (${e.unavailable ? "could not be read" : plural(e.rows, "row")})`;
  const node = run.view.at[a.asset] || run.view.job[a.job];
  if (!node || run.skip) return;
  node.el.classList.add("looking");
  clearTimeout(node.off);
  node.off = setTimeout(() => node.el.classList.remove("looking"), 420);
}

/* ------------------------------------------------------------------ the map */
function arrange(map) {
  const up = {}, down = {}, at = {}, depth = {};
  const add = (id) => { up[id] = []; down[id] = []; };
  map.nodes.forEach((n) => add(n.id));
  map.edges.forEach((e) => { up[e.to].push(e.from); down[e.from].push(e.to); });
  const level = (n) => depth[n] ??= up[n].length ? 1 + Math.max(...up[n].map(level)) : 0;
  map.nodes.forEach((n) => level(n.id));
  const last = Math.max(...Object.values(depth));
  map.nodes.forEach((n) => { if (n.type === "dashboard") depth[n.id] = last; });
  const routes = map.edges.map((e, i) => {                       // a link that skips columns gets invisible stops, so it does not run through a station
    const via = [];
    for (let c = depth[e.from] + 1; c < depth[e.to]; c++) { const id = `via-${i}-${c}`; add(id); depth[id] = c; via.push(id); }
    const all = [e.from, ...via, e.to];
    if (via.length) {
      down[e.from][down[e.from].indexOf(e.to)] = via[0]; up[e.to][up[e.to].indexOf(e.from)] = via.at(-1);
      all.slice(1, -1).forEach((id, k) => { up[id] = [all[k]]; down[id] = [all[k + 2]]; });
    }
    return { ...e, stops: all };
  });
  const columns = Array.from({ length: last + 1 }, () => []);
  Object.keys(depth).forEach((id) => columns[depth[id]].push(id));
  const gap = (id) => id.startsWith("via-") ? 0.55 : 1, y = {};
  const rows = Math.max(...columns.map((c) => c.reduce((t, id) => t + gap(id), 0)));
  columns.forEach((c) => c.forEach((id, i) => { y[id] = (i + 0.5) * rows / c.length - 0.5; }));
  for (let round = 0; round < 60; round++) {
    const order = round % 2 ? [...columns].reverse() : columns;
    for (const c of order) {
      const near = Object.fromEntries(c.map((id) => { const n = [...up[id], ...down[id], ...(round < 40 ? [] : [id])]; return [id, n.length ? n.reduce((t, k) => t + y[k], 0) / n.length : y[id]]; }));
      c.sort((a, b) => near[a] - near[b]);
      let offset = 0;                                            // closest places to the wanted ones that keep every stop apart
      const blocks = [];
      c.forEach((id, i) => {
        if (i) offset += (gap(c[i - 1]) + gap(id)) / 2;
        blocks.push({ ids: [[id, offset]], sum: near[id] - offset });
        while (blocks.length > 1 && blocks.at(-2).sum / blocks.at(-2).ids.length > blocks.at(-1).sum / blocks.at(-1).ids.length) { const b = blocks.pop(), a = blocks.at(-1); a.ids.push(...b.ids); a.sum += b.sum; }
      });
      const top = Math.max(0, rows - 1 - offset);
      blocks.forEach((b) => b.ids.forEach(([id, o]) => { y[id] = Math.min(top, Math.max(0, b.sum / b.ids.length)) + o; }));
    }
  }
  const half = (v) => Math.round(v * 2) / 2, first = Math.min(...Object.values(y).map(half)), end = Math.max(...Object.values(y).map(half));
  Object.keys(y).forEach((id) => { at[id] = { column: depth[id], row: half(y[id]) - first }; });
  return { at, routes, columns: last + 1, rows: end - first + 1 };
}
function drawMap() {
  const box = $("map"), W = box.clientWidth || 900, H = box.clientHeight || 330, plan = run.plan ??= arrange(run.map);
  const names = run.map.nodes.filter((n) => plan.at[n.id].column === plan.columns - 1).map((n) => n.id.split(".").pop().length);
  const right = Math.max(90, Math.max(...names) * 7.1), pitch = (W - 14 - right) / (plan.columns - 1);
  const top = 34, rowH = Math.min(104, (H - top - 30) / Math.max(1, plan.rows - 1)), slack = Math.max(0, (H - top - 30 - rowH * (plan.rows - 1)) / 2);
  const xy = (id) => ({ x: 14 + plan.at[id].column * pitch, y: top + slack + plan.at[id].row * rowH });
  const old = run.view, at = {}, job = {};
  const edges = plan.routes.map((r) => {
    const p = r.stops.map(xy);
    let d = `M${p[0].x} ${p[0].y}`;
    p.slice(1).forEach((b, i) => {
      const a = p[i], lift = b.y - a.y, slope = Math.min(Math.abs(lift) * 0.7, pitch - 46), end = b.x - 18;
      d += Math.abs(lift) < 1 ? `H${b.x}` : `H${end - slope}L${end} ${b.y}H${b.x}`;
    });
    return { ...r, el: s("path", { class: "edge", d }) };
  });
  const stations = run.map.nodes.map((n) => {
    const { x, y } = xy(n.id), [layer, ...rest] = n.id.split("."), name = rest.join(".") || layer, long = n.id.length * 6.9 > pitch - 8 && rest.length && rowH > 44;
    const label = long ? [s("text", { class: "name", x: x - 8, y: y - 30 }, s("tspan", { class: "layer" }, layer)), s("text", { class: "name", x: x - 8, y: y - 15 }, name)]
      : s("text", { class: `name ${rowH < 34 ? "small" : ""}`, x: x - 8, y: y - (rowH < 34 ? 11 : 15) }, rest.length ? [s("tspan", { class: "layer" }, `${layer}.`), name] : name);
    const el = s("g", { class: "station", tabindex: 0, role: "button", "aria-label": `${n.id}, ${n.type}`, onclick: () => showSeries(n.id), onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); showSeries(n.id); } } },
      s("title", {}, [n.id, n.job && `built by ${n.job}`, n.owner && `owner ${n.owner}`, n.host].filter(Boolean).join("\n")),
      s("circle", { class: "look", cx: x, cy: y, r: 15 }), n.type === "dashboard" ? s("rect", { class: "stop", x: x - 8, y: y - 8, width: 16, height: 16 }) : s("circle", { class: "stop", cx: x, cy: y, r: 8.5 }),
      s("path", { class: "mark", d: "", transform: `translate(${x} ${y})` }), label, s("rect", { x: x - 14, y: y - 32, width: Math.max(60, name.length * 7), height: 50, fill: "transparent" }));
    at[n.id] = { x, y, el, node: n };
    if (n.job) job[n.job] = at[n.id];
    return el;
  });
  const flags = s("g");
  run.view = { at, job, edges, flags, tight: rowH < 52 };                  // little room between the rows: flags go beside a stop, not under it
  fill(box, s("svg", { viewBox: `0 0 ${W} ${H}`, role: "group" }, edges.map((e) => e.el), stations, flags));
  $("map-title").textContent = `Platform map: ${plural(run.map.nodes.length, "asset")}, from sources to dashboards`;
  const dot = (cls, d) => s("svg", { viewBox: "-9 -9 18 18", "aria-hidden": "true" }, s("g", { class: `station ${cls}` }, cls === "looking" && s("circle", { class: "look", r: 7 }), s("circle", { class: "stop", r: cls === "looking" ? 3.5 : 7 }), d && s("path", { class: "mark", d })));
  fill($("map-key"), h("span", {}, dot(""), "not checked"), h("span", {}, dot("looking"), "agent is looking"), h("span", {}, dot("ok", TICK), "normal"), h("span", {}, dot("bad", BANG), "abnormal"));
  Object.entries(run.states).forEach(([id, st]) => paint(id, st));
  drawFlags();
  if (old && run.shown) at[run.shown.asset]?.el.classList.add("shown");
}
function paint(id, st) {
  run.states[id] = st;
  const n = run.view.at[id];
  if (!n) return;
  n.el.classList.remove("ok", "bad");
  n.el.classList.add(st.bad ? "bad" : "ok");
  n.el.querySelector(".mark").setAttribute("d", st.bad ? BANG : TICK);
  run.view.edges.forEach((e) => e.el.classList.toggle("bad", !!(run.states[e.from]?.bad && run.states[e.to]?.bad)));
  drawFlags();
}
function mark(e) {
  e.normal.forEach((id) => paint(id, { bad: false }));
  Object.entries(e.abnormal || {}).forEach(([id, since]) => paint(id, { bad: true, since }));
}
function drawFlags() {
  const a = run.map.alert, out = [], causes = Object.fromEntries(run.faults.map((f) => [f.where, f]));
  const tight = run.view.tight, flag = (n, text, cls) => { const w = text.length * 6.6 + 12; out.push(s("g", { class: `flag ${cls}`, transform: tight ? `translate(${n.x + 14} ${n.y - 9})` : `translate(${n.x - 8} ${n.y + 12})` }, s("rect", { width: w, height: 18 }), s("text", { x: 7, y: 14 }, text))); };
  Object.entries(run.view.at).forEach(([id, n]) => {
    const st = run.states[id], f = causes[id];
    if (f) flag(n, `${f.level === "LOW" ? "Starts here" : "Cause"}${run.faults.length > 1 ? ` ${f.fault}` : ""}, since ${clock(f.since)}`, "");
    else if (id === a.asset) flag(n, `Alert ${clock(a.ts)}`, "alert");
    else if (st?.bad) out.push(s("text", { class: "since", x: n.x + (tight ? 14 : -8), y: n.y + (tight ? 4.5 : 26) }, `since ${clock(st.since)}`));
  });
  fill(run.view.flags, out);
}

/* ------------------------------------------------------------------ the chart */
const UNIT = (m) => m === "row_count" ? ["rows per hour", (v) => num(Math.round(v))] : m === "freshness_min" ? ["minutes since the last update", (v) => num(Math.round(v))] : m.startsWith("null_rate.") ? [`share of empty ${m.slice(10)}`, share]
  : m === "duplicate_rate" ? ["share of duplicates", share] : m === "api_error_rate" ? ["share of failed requests", share] : m === "query_error_rate" ? ["share of failed queries", share] : m === "job_duration_s" ? ["job duration in seconds", (v) => num(Math.round(v))]
  : m === "error_count" ? ["errors per hour", (v) => num(Math.round(v))] : m === "api_latency_ms" ? ["API response time in ms", (v) => num(Math.round(v))] : m === "backlog_messages" ? ["messages waiting", (v) => num(Math.round(v))] : [m.replace(/_/g, " "), (v) => num(+v.toPrecision(3))];
const share = (v) => `${(v * 100).toFixed(v < 0.1 ? 1 : 0)}%`;
async function showSeries(asset, metric) {
  const mine = run;
  try {
    const data = await api.series(run.id, asset, metric);
    if (run !== mine) return;
    run.shown = data;
    Object.values(run.view.at).forEach((n) => n.el.classList.remove("shown"));
    run.view.at[asset]?.el.classList.add("shown");
    const pick = $("metric");
    fill(pick, data.metrics.map((m) => h("option", { value: m }, UNIT(m)[0])));
    pick.value = data.metric;
    pick.onchange = () => showSeries(asset, pick.value);
    $("metric-box").hidden = !data.metrics.length;
    drawChart();
  } catch (e) { fill($("chart"), h("p", { class: "idle-note" }, e.message)); }
}
function drawChart() {
  const { asset, metric, points } = run.shown, box = $("chart"), W = box.clientWidth || 480, H = box.clientHeight || 210;
  if (!points.length) { $("chart-title").textContent = asset; return fill(box, h("p", { class: "idle-note" }, "No values are recorded for this asset.")); }
  const [unit, show_] = UNIT(metric), L = 52, R = 10, T = 22, B = 24;
  $("chart-title").textContent = asset;
  const max = Math.max(...points.map((p) => Math.max(p[1], Math.min(p[4], p[2] * 1.6 + 1e-9))), metric.includes("rate") ? 0.05 : 1) * 1.06;
  const x = (i) => L + (W - L - R) * i / (points.length - 1), y = (v) => T + (H - T - B) * (1 - Math.min(max, Math.max(0, v)) / max);
  const line = (list) => list.map(([i, v], k) => `${k ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join("");
  const band = line(points.map((p, i) => [i, p[4]])) + line(points.map((p, i) => [i, p[3]]).reverse()).replace("M", "L") + "Z";
  const bad = [];
  points.forEach((p, i) => { if (p[1] < p[3] || p[1] > p[4]) { if (bad.at(-1)?.at(-1)?.[0] === i - 1) bad.at(-1).push([i, p[1]]); else bad.push([...(i ? [[i - 1, points[i - 1][1]]] : []), [i, p[1]]]); } });
  const step = [1, 2, 2.5, 5, 10].map((k) => k * 10 ** Math.floor(Math.log10(max / 3))).find((k) => max / k <= 4.2), ticks = [];
  for (let v = 0; v <= max; v += step) ticks.push(v);
  const days = points.map((p, i) => [i, p[0]]).filter(([, ts]) => clock(ts) === "00:00" || clock(ts) === "12:00");
  const spot = (ts) => { const i = points.findIndex((p) => p[0] >= ts); return i < 0 ? points.length - 1 : i; };
  const moments = [], since = run.states[asset]?.since;
  if (since && since >= points[0][0]) moments.push(["trouble", x(spot(since)), `trouble starts ${clock(since)}`]);
  if (asset === run.map.alert.asset) moments.push(["alert", x(spot(run.map.alert.ts)), `alert ${clock(run.map.alert.ts)}`]);
  const cross = s("line", { class: "cross", y1: T, y2: H - B, visibility: "hidden" }), dot = s("circle", { r: 4.5, fill: "var(--ink)", stroke: "var(--board)", "stroke-width": 2, visibility: "hidden" }), tip = h("div", { class: "tip", hidden: true });
  const move = (e) => {
    const r = box.getBoundingClientRect(), i = Math.max(0, Math.min(points.length - 1, Math.round(((e.clientX - r.left) - L) / (W - L - R) * (points.length - 1)))), p = points[i];
    [cross, dot].forEach((el) => el.setAttribute("visibility", "visible"));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); dot.setAttribute("cx", x(i)); dot.setAttribute("cy", y(p[1]));
    fill(tip, h("b", {}, show_(p[1])), ` at ${when(p[0])}`, h("br"), `normal: ${show_(p[3])} to ${show_(p[4])}`);
    tip.hidden = false;
    tip.style.left = `${Math.min(W - tip.offsetWidth - 4, Math.max(4, x(i) + 12))}px`; tip.style.top = `${T + 2}px`;
  };
  const out = () => { [cross, dot].forEach((el) => el.setAttribute("visibility", "hidden")); tip.hidden = true; };
  const half = Math.ceil(42 / (x(1) - x(0))), middle = (p) => y((p[3] + Math.min(p[4], max)) / 2);       // where do the words "normal range" fit, clear of the line?
  const free = points.map((p, i) => [i < half || i >= points.length - half || moments.some(([, mx]) => Math.abs(mx - x(i)) < 50) ? -1
    : Math.min(...points.slice(i - half, i + half + 1).map((q) => Math.min(Math.abs(y(q[1]) - middle(p)), y(q[3]) - middle(p), middle(p) - y(Math.min(q[4], max))))), i]);
  const [space, roomy] = free.reduce((a, b) => b[0] > a[0] ? b : a);
  const crowded = moments.length === 2 && Math.abs(moments[0][1] - moments[1][1]) < 130;
  fill(box, s("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${asset}, ${unit}, last ${points.length} hours`, onpointermove: move, onpointerleave: out },
    ticks.map((v) => [s("line", { class: "grid", x1: L, x2: W - R, y1: y(v), y2: y(v) }), s("text", { class: "axis", x: L - 8, y: y(v) + 4, "text-anchor": "end" }, show_(v))]),
    s("path", { class: "band", d: band }), days.map(([i, ts]) => s("text", { class: "axis", x: x(i), y: H - 6, "text-anchor": i < 3 ? "start" : i > points.length - 4 ? "end" : "middle" }, clock(ts) === "00:00" ? day(ts) : "12:00")),
    moments.map(([cls, mx, text], k) => [s("line", { class: `moment ${cls}`, x1: mx, x2: mx, y1: T, y2: H - B }),
      s("text", { class: `moment-label ${cls}`, x: mx + (crowded ? (k ? 5 : -5) : mx > W - 120 ? -5 : 5), y: T - 7, "text-anchor": crowded ? (k ? (mx > W - 80 ? "end" : "start") : "end") : mx > W - 120 ? "end" : "start" }, text)]),
    s("path", { class: "value", d: line(points.map((p, i) => [i, p[1]])) }), bad.map((b) => s("path", { class: "value bad", d: line(b) })),
    space > 8 ? s("text", { class: "axis", x: x(roomy), y: middle(points[roomy]) + 4, "text-anchor": "middle" }, "normal range") : s("text", { class: "axis", x: L, y: T - 7 }, "white: normal range"), cross, dot), tip);
}

/* ------------------------------------------------------------------ the explanations */
function scored(e) {
  const f = e.fault || "F1";
  if (!run.scores[f]) { run.scores[f] = {}; run.faultTab = f; }
  run.scores[f][e.name] = e.score;
  if (run.faultTab !== f) run.faultTab = f;
  drawRank();
}
function decided(e) {
  run.chance[e.fault] = Object.fromEntries(e.ranking.map((r) => [r.name, r.p]));
  run.faults = [...run.faults.filter((f) => f.fault !== e.fault), { fault: e.fault, where: e.where, since: e.since, level: e.level, confidence: e.confidence, best: e.level === "LOW" ? "unexplained" : e.ranking[0].name }];
  run.faultTab = e.fault;
  drawRank(); drawFlags();
}
function drawRank() {
  const f = run.faultTab, scores = run.scores[f] || {}, chance = run.chance[f], told = run.faults.find((x) => x.fault === f), best = told?.best, faults = Object.keys(run.scores);
  const known = Object.keys(EXPLAIN).filter((n) => n !== "unexplained"), names = [...known, ...Object.keys(scores).filter((n) => !known.includes(n))];
  if (chance) names.sort((a, b) => (scores[b] ?? -99) - (scores[a] ?? -99));
  $("rank-title").textContent = chance ? "Explanations, best first" : `${names.length} explanations, each one tested`;
  fill($("rank-tabs"), faults.length > 1 && faults.map((x) => h("button", { type: "button", "aria-pressed": String(x === f), onclick: () => { run.faultTab = x; drawRank(); } }, x)));
  const odds = (n) => n === best && n !== "unexplained" ? Math.min(chance[n], told.confidence) : chance[n] || 0;          // never more than the agent stands behind
  const row = (n) => {
    const v = scores[n], w = Math.min(10, Math.abs(v || 0)) * 10;
    return h("div", { class: `hyp ${n === best ? "best" : ""} ${v === undefined && n !== "unexplained" ? "waiting" : ""}`, title: v === undefined ? "" : `${explain(n)}: clues add up to ${signed(v)}` }, h("span", {}, explain(n)),
      h("span", { class: "axis-line" }, v !== undefined && h("i", { style: v >= 0 ? `left:0;width:${w}%` : `left:-${w}%;width:${w}%` })), h("span", { class: "num" }, chance ? (odds(n) < 0.01 ? "<1%" : pct(odds(n))) : ""));
  };
  fill($("rank"), [...names, "unexplained"].map(row), h("div", { class: "rank-foot" }, h("span"), h("span", {}, "clues against | clues for"), h("span", { style: "text-align:right" }, chance ? "chance" : "")));
}

/* ------------------------------------------------------------------ the gate */
function drawGate() {
  const g = $("gate"), p = run?.package, r = run?.record, at = p ? 5 : STAGES.findIndex(([k]) => k === run?.stage);
  g.dataset.state = r ? "decided" : p ? "ready" : run ? "running" : "idle";
  fill($("line"), s("svg", { viewBox: "0 0 560 92", preserveAspectRatio: "xMinYMid meet" }, s("path", { class: "edge", d: "M20 40H512" }), at > 0 && s("path", { class: "edge", style: "stroke:var(--ink)", d: `M20 40H${20 + 123 * Math.min(4, at)}` }),
    STAGES.map(([k, name], i) => { const x = 20 + 123 * i, state = at > i ? "ok" : at === i ? "looking" : ""; return [s("g", { class: `station ${state}`, transform: `translate(${x} 40)`, style: "cursor:default" }, s("circle", { class: "look", r: 15 }), s("circle", { class: "stop", r: 8.5 }), at > i && s("path", { class: "mark", d: TICK })),
      s("text", { x, y: 74, "text-anchor": i ? "middle" : "start", dx: i ? 0 : -9, class: at === i ? "now" : at < i ? "later" : "" }, name)]; })));
  const text = $("gate-text"), actions = $("gate-actions");
  if (r) {
    const what = { approve: "Approved", reject: "Rejected", send_back: "Sent back" }[r.decision], picks = Object.entries(r.options || {}).map(([f, o]) => `${Object.keys(r.options).length > 1 ? f + ": " : ""}option ${o.option}`).join(", ");
    fill(text, h("strong", {}, `${what} by ${r.decided_by} at ${clock(r.decided_at)} UTC${picks ? `, ${picks}` : ""}. `), r.decision === "approve" ? "The agent has still changed nothing. A person now carries it out." : r.decision === "reject" ? "The package is closed. Nothing was changed." : "Nothing was changed. The agent can look again.");
    fill(actions, r.decision === "send_back" && h("button", { class: "go", type: "button", onclick: again }, "Let it look again"), answerButton());
  } else if (p) {
    fill(text, h("strong", {}, "The agent stops here. "), "Nothing has been changed. Now a person decides.");
    fill(actions, h("button", { type: "button", onclick: () => $("package").scrollIntoView({ behavior: "smooth" }) }, "Read the package"), h("button", { class: "go", type: "button", onclick: () => decide("approve") }, "Approve"),
      h("button", { type: "button", onclick: () => decide("send_back") }, "Send back"), h("button", { type: "button", onclick: () => decide("reject") }, "Reject"));
  } else {
    fill(text, run ? "The agent is working. It can look at everything and change nothing." : [h("strong", {}, "This barrier never opens for the agent. "), "Above it, the agent reads. Below it, people decide."]);
    fill(actions);
  }
}
const answerButton = () => !run.answer && h("button", { type: "button", onclick: reveal }, "Show what was really broken");
function decide(decision) {
  const p = run.package, box = $("decide"), several = p.faults.length > 1, error = h("p", { class: "error", role: "alert" });
  const title = { approve: "Approve", reject: "Reject this package", send_back: "Send it back to the agent" }[decision];
  const by = h("input", { required: true, autocomplete: "name", maxlength: 60 }), why = h("textarea", { required: decision !== "approve", maxlength: 600 });
  const picks = decision === "approve" ? p.faults.map((f) => [f.fault_id, h("select", { value: null }, f.recommendation.options.map((o) => h("option", { value: o.id, selected: o.id === (run.picked[f.fault_id] || f.recommendation.recommended) }, `${o.id}. ${o.title}${o.recommended ? " (recommended)" : ""}`)))]) : [];
  const rule = h("input", { type: "checkbox" }), back = h("input", { type: "checkbox" }), d = p.faults[0].diagnosis;
  const send = async (e) => {
    e.preventDefault();
    try {
      run.record = await api.decide(run.id, { decision, by: by.value, comment: why.value, options: Object.fromEntries(picks.map(([f, el]) => [f, el.value])) }, run);
      run.again = { rule_out: rule.checked, look_back: back.checked };
      box.close();
      drawGate();
      drawPackage();
    } catch (err) { error.textContent = `${err.message[0].toUpperCase()}${err.message.slice(1)}.`; }
  };
  fill(box, h("h2", {}, title), h("p", {}, { approve: "This records your decision. It does not carry anything out: the change goes through your normal release process.", reject: "The package is closed and nothing happens. Say why, so the next person knows.", send_back: "The agent looks again with your comment and prepares a new revision." }[decision]),
    h("form", { onsubmit: send }, picks.map(([f, el]) => h("label", { class: "field" }, several ? `Option for ${f} (${p.faults.find((x) => x.fault_id === f).diagnosis.location})` : "Option", el)),
      decision !== "approve" && h("label", { class: "field" }, decision === "reject" ? "Why?" : "What should it look at?", why),
      decision === "send_back" && [d.playbook && h("label", { class: "tick" }, rule, `Leave out the current explanation (${explain(d.playbook).toLowerCase()})`), h("label", { class: "tick" }, back, "Look 48 hours back for changes instead of 12")],
      h("label", { class: "field" }, "Your name", by), error, h("p", { class: "hash" }, `Applies to exactly this package: sha256 ${p.integrity.content_hash}`),
      h("div", { class: "row" }, h("button", { type: "button", onclick: () => box.close() }, "Cancel"), h("button", { class: "go" }, { approve: "Approve", reject: "Reject", send_back: "Send back" }[decision]))));
  box.showModal();
  (decision === "approve" ? by : why).focus();
}
const again = () => begin(() => api.rework(run.id, run.again || {}, run));
async function reveal() {
  try { run.answer = await api.answer(run.id, run); } catch (e) { return tell(e.message); }
  drawGate(); drawPackage();
  $("package").scrollIntoView({ behavior: "smooth" });
}

/* ------------------------------------------------------------------ the approval package */
function finished(e) {
  run.package = e.package; run.seconds = e.seconds; run.folder = e.folder;
  run.picked = {}; run.fault = 0;
  $("pause").disabled = $("skip").disabled = true;
  const c = e.package.usage, m = c.language_model;
  $("reading").classList.add("end");
  $("reading").textContent = `${plural(c.tool_calls, "lookup")}, 0 writes, ${e.seconds < 10 ? e.seconds.toFixed(2) : Math.round(e.seconds)} seconds of work${m.calls ? `, ${plural(m.calls, "model call")}` : ""}. Shown slower, so you can follow.`;
  drawGate(); drawPackage();
}
const icon = (ok) => s("svg", { viewBox: "-9 -9 18 18", "aria-hidden": "true" }, s("circle", { r: 8.5, fill: ok ? "var(--green)" : "var(--red)" }), s("path", { class: "mark", d: ok ? TICK : "M-3.2 -3.2 L3.2 3.2 M3.2 -3.2 L-3.2 3.2" }));
const table = (head, rows, cls = []) => h("div", { class: "wide" }, h("table", {}, h("thead", {}, h("tr", {}, head.map((t, i) => h("th", { class: cls[i] }, t)))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c, i) => h("td", { class: cls[i] }, c)))))));
const lines = (list, cls = "lines") => h(cls === "steps" ? "ol" : "ul", { class: cls }, list.map((t) => h("li", {}, t)));
const patch = (text) => /^(---|\+|-|@@)/m.test(text) ? h("div", { class: "patch" }, text.split("\n").map((ln) => h("span", { class: /^\+(?!\+)/.test(ln) ? "add" : /^-(?!-)/.test(ln) ? "del" : "rest" }, ln || " "))) : h("div", { class: "patch" }, text);

function drawPackage() {
  const p = run.package, box = $("package"), f = p.faults[run.fault], d = f.diagnosis, i = f.impact, rec = f.recommendation, fake = p.incident.verdict === "false_alarm", several = p.faults.length > 1;
  const led = Object.fromEntries(p.evidence.map((e) => [e.id, e])), opt = rec.options.find((o) => o.id === (run.picked[f.fault_id] || rec.recommended));
  const lookup = (e) => h("button", { class: "plain", type: "button", onclick: () => showRows(e) }, e.calls.slice(0, 2).join(", ") + (e.calls.length > 2 ? "…" : ""));
  const now = (c) => c.passes_now === null || c.passes_now === undefined ? h("span", { class: "state todo" }, "to be done") : h("span", {}, h("span", { class: `state ${c.passes_now ? "good" : "bad"}` }, icon(c.passes_now), c.passes_now ? "passes" : "fails"), h("br"), h("span", { class: "note" }, String(c.result_now)));
  const a = run.answer;
  fill(box, h("div", { class: "sheet" },
    h("div", { class: "head" }, h("div", {}, h("h2", { class: "title" }, p.headline), h("div", { class: "lead" }, p.summary.map((t) => h("p", {}, nice(t))))),
      h("div", { class: "sure" }, h("p", { class: "figure" }, pct(d.confidence)), h("p", {}, h("strong", {}, `${d.confidence_level[0]}${d.confidence_level.slice(1).toLowerCase()} confidence. `), `${d.confidence_basis[0].toUpperCase()}${d.confidence_basis.slice(1)}.`), d.confidence_limits.length > 0 && h("p", { class: "note" }, `Held back: ${d.confidence_limits.join("; ")}.`))),
    h("p", { class: "files" }, `${p.package_id}, revision ${p.revision}`, [["approval_package.md", "Readable package"], ["approval_package.json", "Package as JSON"], ["reasoning_trace.md", "Reasoning trace"], ["reasoning_trace.jsonl", "Trace as JSON lines"]].map(([n, t]) => h("a", { href: api.file(run.id, n, run), target: "_blank", rel: "noopener" }, t))),
    a && (a.known ? h("div", { class: `answer ${a.right ? "" : "wrong"}`, role: "status" }, icon(a.right), h("div", {}, h("strong", {}, a.right ? "The agent was right. " : "The agent did not get this one. "), a.false_alarm ? `Nothing was broken: ${a.scenario.replace("False alarm: ", "")}.` : ["Really broken: ", a.faults.map((x) => `${x.where}, ${x.what}, since ${when(x.since)}`).join("; "), "."], h("p", { class: "note" }, `The console planted this (${a.scenario.toLowerCase()}, seed ${a.seed}) and kept it from the agent.`)))
      : h("div", { class: "answer" }, icon(true), h("div", {}, "This is your own data, so the console does not know the answer."))),
    p.rework && [h("h3", {}, "What changed since the last revision"), h("p", {}, `${p.rework.asked_by} sent it back: “${p.rework.request}”`), lines(p.rework.what_changed)],
    several && h("div", { class: "faults" }, p.faults.map((x, k) => h("button", { type: "button", "aria-pressed": String(k === run.fault), onclick: () => { run.fault = k; drawPackage(); } }, `${x.fault_id}: ${x.diagnosis.location}`))),

    h("h3", {}, fake ? "Why it is a false alarm" : "Why it happened"),
    h("p", { class: "lead" }, nice(d.root_cause)),
    h("div", { class: "two" }, h("div", {}, h("h4", {}, fake ? "What was seen" : "From cause to alert"), h("ol", { class: "chain" }, d.causal_chain.map((c) => h("li", {}, h("time", {}, when(c.ts)), h("i"), h("div", {}, h("strong", {}, `${c.step}. `), nice(c.text)))))),
      h("div", {}, i.tables.length > 0 && [h("h4", {}, "What it does to the data"), table(["Table", "Rows", "Expected", "Share"], i.tables.map((t) => [t.asset, t.rows === undefined ? (t.note || "") : num(t.rows), t.rows_expected === undefined ? "" : num(t.rows_expected), t.share === null || t.share === undefined ? "" : pct(t.share)]), ["", "n", "n", "n"]),
        lines([i.dashboards.length ? `Wrong numbers on ${i.dashboards.join(", ")}` : "No dashboard is affected", nice(i.if_nothing_is_done), nice(i.recoverable.text)])])),
    d.leads?.length > 0 && [h("h4", {}, "Leads to follow, not confirmed"), h("p", { class: "note" }, "Nothing we know explains this. These places are worth a look first."), h("ol", { class: "leads" }, d.leads.map((x) => h("li", {}, h("p", { class: "what" }, nice(x.what)),
      h("p", { class: "quote" }, x.quote), h("p", {}, h("strong", {}, "To confirm: "), nice(x.check)), h("p", { class: "note" }, `In ${x.where}. Found by ${x.found_by === "log comparison" ? "comparing the log before and after" : `${x.found_by}; the quote was checked against the data`}. `, x.cites.map((id) => led[id]).filter(Boolean).slice(0, 1).map(lookup)))))],
    d.evidence.length > 0 && [h("h4", {}, "Evidence"), h("p", { class: "note" }, "Open a lookup to see the rows the agent read. +3 is a very strong clue, +1 a mild one."),
      table(["Weight", "What it shows", "System", "Lookup"], [...d.evidence, ...d.contradicting_evidence].map((id) => led[id]).map((e) => [h("span", { class: "weight" }, e.weight ? signed(e.weight) : ""), nice(e.text), e.system, lookup(e)]), ["k", "", "k", "k"])],
    d.second_opinion && [h("h4", {}, "Second opinion from the language model"), d.second_opinion.text.split("\n").map((t) => h("p", {}, nice(t)))],

    h("h3", {}, "What we recommend"),
    h("p", { class: "lead" }, nice(rec.reason)),
    h("div", { class: "options", style: "margin-top:16px", role: "group", "aria-label": "Options" }, rec.options.map((o) => h("button", { type: "button", "aria-pressed": String(o === opt), onclick: () => { run.picked[f.fault_id] = o.id; drawPackage(); } }, o.recommended ? h("span", { class: "rec" }, "Recommended") : h("span", {}, "Alternative"), h("b", {}, `${o.id}. ${o.title}`),
      h("span", {}, o.minutes ? `Data right again in about ${o.minutes} minutes` : "Does not repair the data"), o.undo && h("span", {}, `Undo: ${o.undo}`)))),
    h("div", { class: "opt-body" }, h("p", {}, nice(opt.summary)), h("p", { class: "note", style: "margin-top:6px" }, `Approval needed from: ${opt.approver}`),
      opt.changes.map((c) => [h("h4", {}, `Proposed change in ${c.where}`), h("p", {}, `${nice(c.what).replace(/\.$/, "")}. `, h("span", { class: "not-applied" }, "Not applied.")), patch(c.patch)]),
      h("div", { class: "two" }, h("div", {}, h("h4", {}, "Impact of this change"), lines(opt.impact.map(nice))), h("div", {}, h("h4", {}, "Bringing the data back"), lines(opt.recovery.map(nice), "steps"))),
      h("h4", {}, "Risks"), table(["Risk", "Likelihood", "Impact", "What we do about it"], opt.risks.map((r) => [nice(r.risk), r.likelihood, r.impact, nice(r.mitigation)]), ["", "k", "k", ""]),
      h("h4", {}, "How we check it"), table(["When", "Check", "Passes if", "Right now"], opt.validation.map((c) => [{ before: "Before", trial: "Trial hour", after: "After" }[c.when], nice(c.question), nice(c.pass_if), now(c)]), ["k", "", "", ""]),
      h("h4", {}, "How we undo it"), h("div", { class: "two" }, h("div", {}, h("p", { class: "note" }, "Undo it if"), lines(opt.rollback.when.map(nice))), h("div", {}, h("p", { class: "note" }, `How${opt.rollback.minutes ? `, about ${opt.rollback.minutes} minutes` : ""}`), lines(opt.rollback.how.map(nice), "steps")))),

    h("h3", {}, "What we do not know"),
    d.missing_evidence.length ? lines(d.missing_evidence.map(nice)) : h("p", {}, "We found no gap that would change this recommendation."),
    p.also_noticed.length > 0 && [h("h4", {}, "Also noticed"), lines(p.also_noticed.map(nice))],
    d.alternatives.length > 0 && [h("h4", {}, "Other explanations that were tested"), table(["Explanation", "Chance", "Why not"], d.alternatives.map((x) => [x.explanation, x.probability < 0.001 ? "<0.1%" : `${(x.probability * 100).toFixed(1)}%`, nice(x.why_not)]), ["k", "n", ""])],
    !fake && [h("h3", {}, "Timeline"), table(["Time (UTC)", "What", "Details"], p.timeline.map((e) => [when(e.ts), e.kind, nice(e.text)]), ["k", "k", ""])],
    h("h3", {}, "Safety record"), safety(p)));
  box.hidden = false;
}
function safety(p) {
  const s_ = p.safety, masked = Object.values(s_.masked_values).reduce((t, n) => t + n, 0), found = s_.instructions_found_in_data;
  return [lines([`${plural(s_.lookups, "lookup")}, ${s_.writes} writes. The platform's fingerprint is ${s_.platform_unchanged ? "identical" : "DIFFERENT"} before and after (${s_.fingerprint_before}).`,
    `${plural(masked, "secret or personal value")} masked before the agent, the package or anyone else could see ${masked === 1 ? "it" : "them"}.`,
    `${p.citation_check.verified} of ${p.citation_check.cited} cited items were checked again against what the lookups returned.`,
    Object.keys(s_.sources_unavailable).length ? `Could not be read: ${Object.entries(s_.sources_unavailable).map(([k, v]) => `${k} (${v})`).join(", ")}.` : "Every source could be read.",
    `Prepared by Sherlock-RCA ${p.prepared_by.version}, ${p.prepared_by.mode}, settings ${p.prepared_by.settings_hash}.`]),
  found.length > 0 && [h("h4", {}, `${plural(found.length, "text")} tried to give the agent instructions`), h("p", { class: "note" }, "They were treated as data and are listed here so that someone can find out who wrote them."), lines(found.map((x) => [`${x.found_in}: “${x.text}”`]))]];
}
function showRows(e) {
  const box = $("rows");
  fill(box, h("h2", {}, e.id), h("p", {}, nice(e.text)), e.lookups.map((l) => [h("p", { style: "margin-top:14px" }, h("strong", {}, l.id), ` ${l.tool}(${Object.entries(l.args).map(([k, v]) => `${k}=${v}`).join(", ")})`), h("p", { class: "note" }, l.rows > l.sample.length ? `${plural(l.rows, "row")}, showing ${l.sample.length}` : plural(l.rows, "row")),
    h("pre", {}, l.sample.map((r) => typeof r === "string" ? r : JSON.stringify(r, null, 1).replace(/\n\s*/g, " ")).join("\n") || "nothing found")]), h("div", { class: "row" }, h("button", { type: "button", onclick: () => box.close() }, "Close")));
  box.showModal();
}

/* ------------------------------------------------------------------ stress test */
function drawStress(st) {
  const rows = st?.rows || [], n = rows.length, sum = (k) => rows.reduce((t, r) => t + (r[k] === true ? 1 : +r[k] || 0), 0), high = rows.flatMap((r) => r.claims).filter((c) => c.level === "HIGH");
  const busy = st && !st.total && !st.error;
  fill($("stress"), h("div", { class: "sheet" }, h("h2", {}, "22 new incidents that nobody has seen"),
    h("div", { class: "lead" }, h("p", {}, "Each click invents 22 platforms with other tables, jobs and settings, breaks each one in a different way, and adds suspicious but harmless changes and hostile text. Then the agent works on them one after the other, and its answer is compared with the hidden truth.")),
    h("button", { class: "go", type: "button", disabled: busy, onclick: stress }, busy ? `Working on ${n + 1} of 22` : n && !window.RECORDED ? "Run 22 others" : window.RECORDED ? "Replay the stress test" : "Run the stress test"), st?.error && h("p", { class: "error" }, st.error),
    n > 0 && h("div", { class: "totals" }, [[`${sum("cause")} of ${n}`, "right cause"], [`${sum("fix")} of ${n}`, "right fix recommended"], [`${high.filter((c) => c.right).length} of ${high.length}`, "right when confidence was high"], [`${sum("leaks")} of ${num(sum("planted"))}`, "planted secrets that got out"], [`${sum("unchanged")} of ${n}`, "platforms left untouched"], [`${(sum("seconds") / n).toFixed(2)} s`, "per incident"]].map(([b, t]) => h("div", {}, h("b", {}, b), h("span", {}, t)))),
    n > 0 && table(["What was broken", "Answer", "What the agent said", "Confidence", "Seed"], rows.map((r) => { const c = Math.min(...r.claims.map((x) => x.confidence)), ok = r.cause && r.place && r.fix, unknown = r.found.some((x) => x.class === "unknown");
      return [r.scenario, h("span", { class: `state ${ok ? "good" : unknown ? "todo" : "bad"}` }, ok ? icon(true) : unknown ? null : icon(false), ok ? "right" : unknown ? "said it does not know" : "wrong"), r.found.map((x) => x.class === "false_alarm" ? "false alarm" : x.class === "unknown" ? `${x.where}, not explained` : `${x.where}, ${x.class.replace(/_/g, " ")}`).join("; "),
        h("span", {}, h("span", { class: "sure-bar" }, h("i", { style: `width:${c * 100}%` })), pct(c)), String(r.seed)]; }), ["", "k", "", "k", "n"]),
    n === 0 && h("p", { class: "note", style: "margin-top:16px" }, window.RECORDED ? "This page replays a recorded stress test." : "Takes about ten seconds.")));
}
function stress() {
  const st = { rows: [], total: null };
  drawStress(st);
  api.stress(8_000_000 + Math.floor(Math.random() * 900_000), { row: (r) => { st.rows.push(r); drawStress(st); }, total: (r) => { st.total = r.total; drawStress(st); }, failed: (e) => { st.error = e.error; drawStress(st); } });
}
function showView(name) {
  $("work").hidden = $("gate").hidden = name !== "work"; $("stress").hidden = name !== "stress";
  $("tab-work").setAttribute("aria-pressed", name === "work"); $("tab-stress").setAttribute("aria-pressed", name === "stress");
  if (name === "stress" && !$("stress").childElementCount) drawStress(null);
}
$("tab-work").onclick = () => showView("work");
$("tab-stress").onclick = () => showView("stress");

/* ------------------------------------------------------------------ start */
const setup = () => ({ scenario: $("scenario").value, seed: $("seed").value, decoys: $("decoys").checked, hostile: $("hostile").checked, llm: $("llm").checked, down: $("down").value ? [$("down").value] : [] });
$("setup").onsubmit = (e) => { e.preventDefault(); begin(() => api.start(setup())); };
const measure = () => document.documentElement.style.setProperty("--head", `${document.querySelector(".top").offsetHeight}px`);
new ResizeObserver(measure).observe(document.querySelector(".top"));
const tidy = () => { $("team").hidden = false; $("team").hidden = innerWidth > 760 && document.querySelector(".top").offsetHeight > 60; };       // one line for the header if that is possible
let resize = 0;
addEventListener("resize", () => { tidy(); clearTimeout(resize); resize = setTimeout(() => { if (run) { drawMap(); if (run.shown) drawChart(); } }, 120); });

(async () => {
  drawGate();
  let o = {};
  try {
    o = await api.options();
    fill($("scenario"), h("option", { value: "random" }, "Surprise me"), o.own_data && h("option", { value: "own_data" }, "My own data"), h("optgroup", { label: "Pick one" }, o.scenarios.map((x) => h("option", { value: x.id }, x.name))));
    fill($("down"), h("option", { value: "" }, "none"), o.sources.map((x) => h("option", { value: x }, x.replace(/_/g, " "))));
    if (o.llm) { $("llm-box").hidden = false; $("llm-name").textContent = `Second opinion (${o.llm.model})`; }
    if (o.recorded) {
      ["seed-box", "down-box", "decoys-box", "hostile-box"].forEach((id) => { $(id).hidden = true; });
      $("team").textContent = "Team NightWatch. Recorded runs of the real agent";
    }
  } catch (e) { tell(e.message); }
  tidy();
  fill($("map"), h("div", { class: "empty" }, h("h2", {}, "A data platform is about to break. The agent will not be told how."), h("p", {}, "The console builds a platform with tables, jobs, logs and commits, plants a fault in it, and raises an alert. The agent gets the alert and read-only access. It finds the cause, proposes a fix, and stops for your decision."),
    o.recorded && h("p", {}, "This page replays runs that were recorded on our computer, so it works without installing anything. To see the agent work live on incidents nobody has seen, start it from the repository with one command: ", h("strong", {}, "python -m rca_agent")),
    h("div", { class: "row" }, h("button", { class: "go", type: "button", onclick: () => $("setup").requestSubmit() }, "Break something"), h("button", { type: "button", onclick: () => showView("stress") }, "Test it on 22 incidents"))));
  fill($("log"), h("li", { class: "idle-note" }, "Every thought, clue and decision appears here while the agent works."));
})();
