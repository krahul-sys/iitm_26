"""Signal analysis: seasonal robust anomaly detection (same-hour baseline + MAD)."""
from __future__ import annotations

import statistics
from dataclasses import dataclass

# absolute noise floors per metric family (prevents tiny-MAD false positives)
FLOORS = {"row_count": 50.0, "freshness_min": 30.0, "null_rate": 0.02, "duplicate_rate": 0.02, "job_duration_s": 120.0,
          "error_count": 1.5, "api_latency_ms": 80.0, "api_error_rate": 0.05, "query_error_rate": 0.02}
Z_THRESH = 4.0


def family(metric: str) -> str:
    return metric.split(".")[0]


@dataclass
class Anomaly:
    asset: str
    metric: str
    anomalous: bool
    onset: str | None = None
    direction: str | None = None   # up | down
    ratio: float | None = None     # current / baseline
    baseline: float | None = None
    current: float | None = None
    persistent: bool = False
    recovered: bool = False
    run_len: int = 0
    max_z: float = 0.0

    def describe(self):
        if not self.anomalous:
            return f"{self.asset}.{self.metric} normal (latest {self.current:.4g} vs baseline {self.baseline:.4g})"
        state = "ongoing" if self.persistent else ("recovered" if self.recovered else "intermittent")
        return (f"{self.asset}.{self.metric} {self.direction} {self.ratio:.2f}x baseline since {self.onset} "
                f"({self.run_len}h, {state}; latest {self.current:.4g} vs baseline {self.baseline:.4g}, max|z|={self.max_z:.1f})")


def scan(asset: str, metric: str, series: list[tuple[str, float]], lookback: int = 48) -> Anomaly:
    vals = [v for _, v in series]
    n = len(vals)
    if n < 30:
        return Anomaly(asset, metric, False, current=vals[-1] if vals else 0, baseline=vals[-1] if vals else 0)
    floor = FLOORS.get(family(metric), 0.01)
    flags, zs, bases = [], [], []
    for i in range(max(24, n - lookback), n):
        ref = [vals[i - 24 * k] for k in range(1, 7) if i - 24 * k >= 0 and i - 24 * k < n - lookback]
        if len(ref) < 2:
            ref = vals[max(0, i - 72):max(1, n - lookback)]
        m = statistics.median(ref)
        mad = statistics.median([abs(x - m) for x in ref]) * 1.4826
        denom = max(mad, 0.1 * abs(m), floor)
        z = (vals[i] - m) / denom
        flags.append(abs(z) > Z_THRESH)
        zs.append(z)
        bases.append(m)
    # most recent run of anomalous points (allowing a 1-point gap)
    last = len(flags) - 1
    runs, i = [], 0
    while i < len(flags):
        if flags[i]:
            j = i
            while j + 1 < len(flags) and (flags[j + 1] or (j + 2 < len(flags) and flags[j + 2])):
                j += 1
            runs.append((i, j))
            i = j + 1
        else:
            i += 1
    off = n - len(flags)
    cur, base = vals[-1], bases[-1]
    if not runs:
        return Anomaly(asset, metric, False, current=cur, baseline=base, max_z=max(abs(z) for z in zs))
    s, e = max(runs, key=lambda r: (r[1] - r[0] + 1, r[1]))
    if runs[-1][1] == last:
        s, e = runs[-1]
    persistent = e == last and (e - s + 1) >= 2
    recovered = e < last - 1
    z_peak = max(zs[s:e + 1], key=abs)
    b = bases[s] if bases[s] else 1e-9
    ref_val = vals[off + e] if not persistent else cur
    return Anomaly(asset, metric, True, onset=series[off + s][0], direction="up" if z_peak > 0 else "down",
                   ratio=(ref_val / b) if b else float("inf"), baseline=b, current=cur, persistent=persistent,
                   recovered=recovered, run_len=e - s + 1, max_z=abs(z_peak))
