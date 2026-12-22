"""CLI.

  python -m rca_agent simulate   --scenario random --seed 7 --out platform_data
  python -m rca_agent investigate --data platform_data --out reports [--llm]
  python -m rca_agent demo       --scenario schema_change --seed 3
  python -m rca_agent benchmark  --n 60
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from collections import Counter, defaultdict

from .agent import RCAAgent
from .report import markdown, save
from .simulator import SCENARIOS, generate


def investigate(data, out, llm=False, verbose=True):
    agent = RCAAgent(data, verbose=verbose)
    try:
        rep = agent.run()
        if llm:
            from .llm import review
            rep["llm_review"] = review(agent, rep)
    finally:
        agent.close()
    if out:
        save(rep, out)
    return rep


def main():
    ap = argparse.ArgumentParser(prog="rca_agent")
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("simulate"); s.add_argument("--scenario", default="random", choices=["random"] + SCENARIOS)
    s.add_argument("--seed", type=int); s.add_argument("--out", default="platform_data"); s.add_argument("--truth", default=".truth/ground_truth.json")
    i = sp.add_parser("investigate"); i.add_argument("--data", default="platform_data"); i.add_argument("--out", default="reports"); i.add_argument("--llm", action="store_true")
    d = sp.add_parser("demo"); d.add_argument("--scenario", default="random", choices=["random"] + SCENARIOS); d.add_argument("--seed", type=int)
    d.add_argument("--llm", action="store_true"); d.add_argument("--out", default="reports")
    b = sp.add_parser("benchmark"); b.add_argument("--n", type=int, default=50); b.add_argument("--start", type=int, default=1000)
    a = ap.parse_args()

    if a.cmd == "simulate":
        tr = generate(a.out, a.scenario, a.seed, truth_path=a.truth)
        print(f"platform snapshot written to {a.out}/ (ground truth hidden in {a.truth})")
    elif a.cmd == "investigate":
        rep = investigate(a.data, a.out, a.llm)
        print("\n" + markdown(rep))
    elif a.cmd == "demo":
        tmp = tempfile.mkdtemp(prefix="platform_")
        tr = generate(tmp, a.scenario, a.seed)
        print(f"== simulated live platform at {tmp} (fault hidden from agent) ==")
        rep = investigate(tmp, a.out, a.llm)
        print("\n" + markdown(rep))
        print(f"== ground truth (revealed after the run): {json.dumps({k: tr[k] for k in ('scenario', 'root_node', 'failure_class', 'trigger')})}")
        shutil.rmtree(tmp, ignore_errors=True)
    elif a.cmd == "benchmark":
        res = defaultdict(Counter)
        conf = []
        for k in range(a.n):
            tmp = tempfile.mkdtemp(prefix="bench_")
            seed = a.start + k
            tr = generate(tmp, "random", seed)
            rep = investigate(tmp, None, verbose=False)
            dg = rep["diagnosis"]
            cls_ok = dg["failure_class"] == tr["failure_class"] or (tr["failure_class"] == "unknown" and dg["confidence_level"] == "LOW")
            loc_ok = tr["root_node"] is None or dg.get("location") == tr["root_node"] or \
                dg.get("location") == (rep.get("origin_detected")) and tr["root_node"] in (dg.get("location"),)
            res[tr["scenario"]]["n"] += 1
            res[tr["scenario"]]["class"] += cls_ok
            res[tr["scenario"]]["location"] += (dg.get("location") == tr["root_node"]) if tr["root_node"] else cls_ok
            res[tr["scenario"]]["ro"] += rep["read_only_audit"]["platform_unchanged"]
            conf.append((dg["confidence"], cls_ok))
            if not cls_ok:
                print(f"  miss seed={seed} truth={tr['scenario']}@{tr['root_node']} got={dg['failure_class']}@{dg.get('location')} conf={dg['confidence']:.2f}")
            shutil.rmtree(tmp, ignore_errors=True)
        print(f"\n{'scenario':<24}{'n':>4}{'class acc':>11}{'where acc':>11}{'read-only':>11}")
        tot = Counter()
        for sc, c in sorted(res.items()):
            print(f"{sc:<24}{c['n']:>4}{c['class'] / c['n']:>11.0%}{c['location'] / c['n']:>11.0%}{c['ro'] / c['n']:>11.0%}")
            tot.update(c)
        print(f"{'TOTAL':<24}{tot['n']:>4}{tot['class'] / tot['n']:>11.0%}{tot['location'] / tot['n']:>11.0%}{tot['ro'] / tot['n']:>11.0%}")
        hi = [ok for c, ok in conf if c >= 0.8]
        print(f"calibration: HIGH-confidence calls = {len(hi)}, of which correct = {sum(hi)}")
        os.makedirs("reports", exist_ok=True)
        with open("reports/benchmark.json", "w") as f:
            json.dump({k: dict(v) for k, v in res.items()}, f, indent=2)


if __name__ == "__main__":
    main()
