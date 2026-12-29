"""Anomaly detection against a seasonal baseline.

A value is compared with the same hour on earlier days of the same kind (weekdays with weekdays, weekends
with weekends), using the median and the median absolute deviation. Days inside the evaluation window are
never part of the baseline, so an ongoing incident cannot make itself look normal.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import timedelta

from .config import DETECT
from .timeutil import fmt, hour_of, parse, shift


def family(metric: str) -> str:
    return metric.split(".")[0]


@dataclass
class Anomaly:
    asset: str
    metric: str
    anomalous: bool = False
    onset: str | None = None
    direction: str | None = None        # up | down
    ratio: float | None = None          # current / normal
    baseline: float = 0.0               # normal value at the latest point
    current: float = 0.0
    persistent: bool = False            # still going on, at least two points
    fresh: bool = False                 # exactly one point, and it is the latest one
    recovered: bool = False
    points: int = 0
    score: float = 0.0                  # largest |z|
    expected: dict = field(default_factory=dict, repr=False)   # ts -> normal value, for impact estimates

    def describe(self) -> str:
        name, show = f"{self.asset}.{self.metric}", _percent if self.metric.startswith(RATES) else _num
        if not self.anomalous:
            return f"{name} is normal ({show(self.current)}, usually about {show(self.baseline)} at this hour)"
        state = "still going on" if self.persistent or self.fresh else "recovered" if self.recovered else "on and off"
        size = ("far above normal" if self.ratio is None or self.ratio >= 20 else f"down to {self.ratio:.0%} of normal" if self.ratio < 0.95 else f"up to {self.ratio:.1f} times normal" if self.ratio >= 1.05
                else f"{self.direction} at times")
        return f"{name} is {size} since {self.onset} ({show(self.current)} now, usually about {show(self.baseline)}; {state})"


RATES = ("null_rate", "duplicate_rate", "api_error_rate", "query_error_rate")


def _percent(v: float) -> str:
    return f"{v:.0%}" if v >= 0.1 else f"{v:.1%}"


def _num(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 100 else f"{v:.1f}" if abs(v) >= 10 else f"{v:.3g}"


class Baseline:
    """Normal level and spread for each hour of the day and kind of day, learned from history before `cutoff`."""

    def __init__(self, metric: str, history: list[tuple[str, float]]):
        self.floor = DETECT["floors"].get(family(metric), DETECT["default_floor"])
        self._slots: dict = {}
        self._any_day: dict = {}
        self._all = [v for _, v in history] or [0.0]
        for ts, v in history:
            dt = parse(ts)
            self._slots.setdefault((dt.hour, dt.weekday() >= 5), []).append(v)
            self._any_day.setdefault(dt.hour, []).append(v)
        self._memo: dict = {}

    def at(self, ts: str) -> tuple[float, float]:
        """(normal value, spread) for this time."""
        dt = parse(ts)
        key = (dt.hour, dt.weekday() >= 5)
        if key not in self._memo:
            need = DETECT["min_reference_points"]
            ref = self._slots.get(key, [])
            ref = ref if len(ref) >= need else self._any_day.get(dt.hour, [])
            ref = ref if len(ref) >= need else self._all
            mid = statistics.median(ref)
            mad = statistics.median(abs(v - mid) for v in ref) * 1.4826
            self._memo[key] = (mid, max(mad, DETECT["relative_floor"] * abs(mid), self.floor))
        return self._memo[key]


def scan(asset: str, metric: str, series, window_h: int | None = None) -> Anomaly:
    """Find the most recent anomaly in a series of (timestamp, value)."""
    out = Anomaly(asset, metric)
    if not series:
        return out
    window_h = window_h or DETECT["evaluation_hours"]
    end = parse(series[-1][0])
    cut = next((i for i, (ts, _) in enumerate(series) if (end - parse(ts)).total_seconds() < window_h * 3600), 0)
    if cut < 24:                                            # short history: keep at least half of it as baseline
        cut = max(1, len(series) // 2)
    base = Baseline(metric, series[:cut])
    recent = series[cut:]
    zs = []
    for ts, v in recent:
        mid, spread = base.at(ts)
        out.expected[ts] = mid
        zs.append((v - mid) / spread)
    out.current, out.baseline = recent[-1][1], out.expected[recent[-1][0]]
    out.score = max(abs(z) for z in zs)
    hit = [abs(z) > DETECT["z_threshold"] for z in zs]
    runs, i = [], 0
    while i < len(hit):                                     # group anomalous points, allowing a one-point gap
        if hit[i]:
            j = i
            while j + 1 < len(hit) and (hit[j + 1] or (j + 2 < len(hit) and hit[j + 2])):
                j += 1
            runs.append((i, j))
            i = j
        i += 1
    if not runs:
        return out
    last = len(hit) - 1
    s, e = runs[-1] if runs[-1][1] == last else max(runs, key=lambda r: (r[1] - r[0], r[1]))
    peak = max(zs[s:e + 1], key=abs)
    out.anomalous, out.onset, out.points = True, recent[s][0], e - s + 1
    out.direction = "up" if peak > 0 else "down"
    out.persistent, out.fresh, out.recovered = e == last and e > s, e == last and e == s, e < last
    if e != last:                                           # over: describe it at its end, not now
        out.current, out.baseline = recent[e][1], out.expected[recent[e][0]]
    out.ratio = out.current / out.baseline if out.baseline else None
    return out


def expected_total(anomaly: Anomaly, series) -> tuple[float, float, int]:
    """(actual, expected, hours) summed from the start of the anomaly, for estimating lost or extra rows."""
    rows = [(v, anomaly.expected[ts]) for ts, v in series if anomaly.onset and ts >= anomaly.onset and ts in anomaly.expected]
    return sum(v for v, _ in rows), sum(x for _, x in rows), len(rows)


def next_hours(series, metric: str, start: str, hours: int) -> float:
    """What a healthy platform would record over the next `hours`, from the seasonal baseline."""
    cut = max(1, len(series) - DETECT["evaluation_hours"])
    base = Baseline(metric, series[:cut])
    t0 = parse(start)
    return sum(base.at(fmt(t0 + timedelta(hours=h + 1)))[0] for h in range(hours))


def survey(case, assets) -> None:
    """Check every metric and the job runs of these assets, and note on the case what is abnormal."""
    if not assets:
        return
    tools, line, maybe = case.tools, case.lineage, []
    for n in assets:
        for m in tools.metric_names(n):
            rows = tools.metric_series(n, m, since=shift(case.as_of, days=-28))
            case.seen[n, m] = rows
            a = scan(n, m, rows)
            if a.persistent:
                case.anomalies.setdefault(n, []).append(a)
            elif a.fresh:
                maybe.append((n, a))
        job = line.meta(n).get("job")
        if job:
            runs = tools.job_runs(job, since=shift(case.as_of, hours=-36))
            k = len(runs)
            while k and runs[k - 1]["status"] != "SUCCESS":        # still failing now; failures that recovered do not count
                k -= 1
            bad = runs[k:]
            if bad:
                case.failures[job] = bad
                case.ledger.add(tools.stage, runs, f"{job}: the last {len(bad)} runs did not succeed, starting {bad[0]['start_ts']} "
                                                   f"(\"{(bad[0]['error'] or bad[0]['status'])[:110]}\")", ts=bad[0]["start_ts"], quotes=[bad[0]["start_ts"]])
    for n, a in maybe:                                             # one odd value counts only if something before it is wrong too
        near = [n, *line.ancestors(n)]
        if n in case.anomalies or any(p in case.anomalies or line.meta(p).get("job") in case.failures for p in near):
            case.anomalies.setdefault(n, []).append(a)
        else:
            case.early_signs.append(a)
    for n in assets:
        first = [a.onset for a in case.anomalies.get(n, [])]
        job = line.meta(n).get("job")
        if job in case.failures:
            first.append(hour_of(case.failures[job][0]["start_ts"]))
        if first:
            case.onsets[n] = min(first)
    bad = {n: case.onsets[n] for n in line.in_order(assets) if n in case.onsets}
    normal = [n for n in assets if n not in bad]
    case.trace.add("thought", tools.stage, f"Checked {len(assets)} asset{'s' if len(assets) != 1 else ''}: {len(normal)} normal, {len(bad)} not."
                   + (f" Abnormal: {', '.join(f'{n} since {t[11:16]}' for n, t in bad.items())}." if bad else ""), normal=normal, abnormal=bad)
