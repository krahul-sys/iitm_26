"""Command line.

  python -m rca_agent                       open the live demo console in the browser (same as `serve`)
  python -m rca_agent demo                  one hidden incident in the terminal, ending at your decision
  python -m rca_agent investigate --data D  work on a platform snapshot or on your own data (see docs/BRING_YOUR_OWN_DATA.md)
  python -m rca_agent decide  RUN approve --by "Asha Rao"
  python -m rca_agent rework  RUN --data D  look again after a package was sent back
  python -m rca_agent simulate              write a random broken platform to a folder
  python -m rca_agent check-data D          is this data ready for the agent?
  python -m rca_agent benchmark             score the agent on fresh random incidents
  python -m rca_agent usage RUNS            models, tokens and lookups used, added up over saved runs
  python -m rca_agent llm-check             test the optional language model with one tiny request
  python -m rca_agent llm-trial             measure the optional language model on simulated incidents

Add -h to any command for its options.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time

from . import approval, benchmark, config
from .agent import Agent
from .connectors import OutageConnector, SourceUnavailable, connect, readiness
from .simulator import ALIASES, NOVEL, SCENARIOS, generate


def investigate(data: str, out: str, as_of=None, down=(), llm=False, echo=True, rework=None) -> tuple[dict, str]:
    """Run the agent on one data folder and save the package and the trace. Returns (package, folder)."""
    reviewer = None
    if llm:
        from .llm import Reviewer
        reviewer = Reviewer()
    source = connect(data)
    agent = Agent(OutageConnector(source, list(down)) if down else source, as_of=as_of, echo=echo, reviewer=reviewer, rework=rework)
    try:
        package = agent.run()
    finally:
        agent.close()
    return package, approval.save(package, agent.trace, os.path.join(out, package["package_id"]))


def brief(package: dict, folder: str) -> str:
    """What someone needs to read before deciding."""
    out = ["", "=" * 100, package["headline"], "=" * 100, *package["summary"], ""]
    for f in package["faults"]:
        d = f["diagnosis"]
        out.append(f"{f['fault_id']}  {d['label']} at {d['location']}   confidence {d['confidence']:.0%} ({d['confidence_level']})")
        out += [f"    ? Lead, not confirmed ({x['found_by']}): {x['what']} \"{x['quote']}\"" for x in d.get("leads", [])]
        for o in f["recommendation"]["options"]:
            out.append(f"    {'>' if o['recommended'] else ' '} {o['id']}. {o['title']}" + (f"   (about {o['minutes']} min, undo: {o['undo']})" if o["minutes"] else ""))
    s = package["safety"]
    out += ["", f"{s['lookups']} read-only lookups, {s['writes']} writes, platform unchanged: {'yes' if s['platform_unchanged'] else 'NO'}, "
                f"{sum(s['masked_values'].values())} private values masked, {len(s['instructions_found_in_data'])} hostile texts ignored",
            f"Full package: {os.path.join(folder, 'approval_package.md')}", "", "STATUS: AWAITING HUMAN APPROVAL. Nothing has been changed."]
    return "\n".join(out)


def ask_for_decision(package: dict, folder: str) -> dict | None:
    """The gate, in the terminal. Records what the person decides, and nothing else."""
    print("\nYour decision:  a = approve   r = reject   s = send back   Enter = decide later")
    choice = input("> ").strip().lower()[:1]
    decision = {"a": "approve", "r": "reject", "s": "send_back"}.get(choice)
    if not decision:
        print(f"Left open. Decide later with:  python -m rca_agent decide {folder} approve --by \"Your Name\"")
        return None
    options = {}
    if decision == "approve":
        for f in package["faults"]:
            opts = [o["id"] for o in f["recommendation"]["options"]]
            pick = input(f"Option for {f['fault_id']} [{'/'.join(opts)}], Enter = {f['recommendation']['recommended']}: ").strip().upper()
            options[f["fault_id"]] = pick or f["recommendation"]["recommended"]
    comment = "" if decision == "approve" else input("Why? ").strip()
    record = approval.decide(package, decision, input("Your name: ").strip(), options, comment, folder)
    print(f"{record['status']} by {record['decided_by']} at {record['decided_at']}. {record['note']}")
    return record


# ------------------------------------------------------------------------------------------------ commands
def cmd_demo(a):
    folder = tempfile.mkdtemp(prefix="platform_")
    try:
        truth = generate(folder, a.scenario, a.seed, layout=a.layout, hostile=a.hostile, decoys=a.decoys)
        print("A simulated data platform is running, and something on it is broken. The agent does not know what.\n")
        package, out = investigate(folder, a.out, down=a.down, llm=a.llm)
        print(brief(package, out))
        if sys.stdin.isatty() and not a.no_input:
            record = ask_for_decision(package, out)
            if record and record["decision"] == "send_back":
                package, out = investigate(folder, a.out, down=a.down, llm=a.llm, rework=approval.rework_request(package, record, look_back_h=48))
                print(brief(package, out))
        print("\nWhat was really broken (hidden from the agent until now):")
        for f in truth["faults"] or [{"where": "nothing", "trigger": f"false alarm, {truth['scenario'].replace('_', ' ')}", "start": ""}]:
            print(f"  {f['where']}: {f['trigger']} {f['start']}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def cmd_investigate(a):
    package, out = investigate(a.data, a.out, a.as_of, a.down, a.llm)
    print(brief(package, out))


def cmd_decide(a):
    options = dict(x.split("=", 1) for x in a.option) if a.option else None
    record = approval.decide(approval.load(a.run), a.decision.replace("-", "_"), a.by, options, a.comment, a.run)
    print(f"{record['status']} by {record['decided_by']}. {record['note']}")


def cmd_rework(a):
    with open(os.path.join(a.run, "decision.json"), encoding="utf-8") as f:
        record = json.load(f)
    if record["decision"] != "send_back":
        raise approval.GateError(f"this package is {record['status']}; only a package that was sent back can be reworked")
    package, out = investigate(a.data, a.out, a.as_of, llm=a.llm, rework=approval.rework_request(approval.load(a.run), record, a.rule_out, a.look_back))
    print(brief(package, out))


def cmd_simulate(a):
    truth = generate(a.out, a.scenario, a.seed, layout=a.layout, hostile=a.hostile, decoys=a.decoys, truth_path=a.truth)
    print(f"Wrote a broken platform to {a.out} (seed {truth['seed']}). The answer is in {a.truth}; do not look before the agent is done.")


def cmd_check_data(a):
    source = connect(a.data)
    try:
        rows = readiness(source)
    finally:
        source.close()
    for name, usable, text in rows:
        print(f"  {'ok     ' if usable else 'MISSING'}  {name:<12} {text}")
    needed = [n for n, usable, _ in rows if not usable and n in ("alert", "lineage", "metrics")]
    print(f"\nNot ready: {', '.join(needed)} must work first." if needed else "\nReady. The agent works with whatever is there; missing sources lower its confidence and are named in the package.")


def cmd_benchmark(a):
    t = time.time()
    if a.official:
        r = benchmark.official(a.start, a.size)
        print("\n" + r["table"])
        if a.save:
            with open(a.save, "w", encoding="utf-8") as f:
                json.dump(r, f, indent=1)
    else:
        rows = benchmark.run(benchmark.jobs_for(a.start, a.size, words="unseen", decoys=True, hostile=True, at_alert=True, twin=True))
        s = benchmark.summary(rows)
        print(benchmark.table(rows))
        print(f"\nHIGH confidence: right {s['high_right']} of {s['high']} times.  Private values leaked: {s['leaks']} of {s['planted']}.  Platform unchanged: {s['unchanged']} of {s['incidents']}.")
        print(f"Validation checks: {s['checks_fail_now']} of {s['checks']} fail while the platform is broken, {s['twin_passed']} of {s['twin_checks']} pass on the same platform without the fault.")
    print(f"Done in {time.time() - t:.0f} s. All incidents are simulated and random (seeds from {a.start}).")


def cmd_usage(a):
    rows = []
    for folder, _, files in os.walk(a.runs):
        if "approval_package.json" in files:
            p = approval.load(folder)
            m = p["usage"]["language_model"]
            rows.append((p["package_id"], p["usage"]["tool_calls"], m["model"] or "none (rules only)", m["calls"], m["input_tokens"], m["output_tokens"]))
    if not rows:
        raise SystemExit(f"no saved runs in {a.runs}")
    print("| Package | Lookups | Language model | Model calls | Tokens in | Tokens out |\n|---|---|---|---|---|---|")
    for r in sorted(rows):
        print("| " + " | ".join(f"{x:,}" if isinstance(x, int) else x for x in r) + " |")
    print(f"| **Total ({len(rows)} runs)** | " + " | ".join([f"{sum(r[1] for r in rows):,}", "", *(f"{sum(r[i] for r in rows):,}" for i in (3, 4, 5))]) + " |")


def cmd_llm_check(a):
    from .llm import check
    print(check())


def cmd_llm_trial(a):
    from . import trial
    trial.run(a.out, a.provider, a.model, a.rounds, a.start)


def cmd_serve(a):
    from .console.server import serve
    serve(a.host, a.port, a.out, a.data, open_browser=not a.no_browser)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m rca_agent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"Sherlock-RCA {config.VERSION} (settings {config.fingerprint()})")
    sub = ap.add_subparsers(dest="cmd")

    def add(name, fn, text):
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(fn=fn)
        return p

    def run_options(p, data=False):
        if data:
            p.add_argument("--data", required=True, help="folder with a platform snapshot, or with a sources.json")
            p.add_argument("--as-of", help="pretend it is this time (UTC, like 2026-12-28T10:00:00Z)")
        p.add_argument("--out", default="runs", help="where to save the package and the trace (default: runs)")
        p.add_argument("--llm", action="store_true", help="ask a language model for a second opinion (needs an API key, see README)")

    def sim_options(p):
        p.add_argument("--scenario", default="random", choices=["random", *SCENARIOS, "unknown_with_hint", *NOVEL, *ALIASES], metavar="NAME", help=f"random or one of: {', '.join(SCENARIOS)}, unknown_with_hint")
        p.add_argument("--seed", type=int, help="repeat a certain random platform")
        p.add_argument("--layout", default="random", choices=["random", "classic"])
        p.add_argument("--hostile", action="store_true", help="plant text that tries to give the agent instructions")
        p.add_argument("--decoys", action="store_true", help="plant harmless changes that look suspicious")

    p = add("serve", cmd_serve, "open the live demo console")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--out", default="runs", help="where packages and traces are saved (default: runs)")
    p.add_argument("--data", help="also offer your own data folder in the console")
    p.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    p = add("demo", cmd_demo, "one hidden incident in the terminal")
    sim_options(p), run_options(p)
    p.add_argument("--down", nargs="*", default=[], choices=benchmark.SOURCES, help="data sources that cannot be reached")
    p.add_argument("--no-input", action="store_true", help="do not ask for a decision")
    p = add("investigate", cmd_investigate, "work on a data folder")
    run_options(p, data=True)
    p.add_argument("--down", nargs="*", default=[], choices=benchmark.SOURCES)
    p = add("decide", cmd_decide, "record a person's decision on a package; nothing is carried out")
    p.add_argument("run", help="folder of the run")
    p.add_argument("decision", choices=["approve", "reject", "send-back"])
    p.add_argument("--by", required=True, help="name of the person who decides")
    p.add_argument("--option", nargs="*", help="which option per fault, like F1=B (default: the recommended one)")
    p.add_argument("--comment", default="", help="needed for reject and send-back")
    p = add("rework", cmd_rework, "look again after a package was sent back")
    p.add_argument("run")
    run_options(p, data=True)
    p.add_argument("--rule-out", nargs="*", default=[], help="explanations to leave out, like access_denied")
    p.add_argument("--look-back", type=int, default=48, help="how many hours back to look for changes")
    p = add("simulate", cmd_simulate, "write a random broken platform")
    sim_options(p)
    p.add_argument("--out", default="platform_data")
    p.add_argument("--truth", default=os.path.join(".truth", "ground_truth.json"))
    p = add("check-data", cmd_check_data, "is this data ready for the agent?")
    p.add_argument("data")
    p = add("benchmark", cmd_benchmark, "score the agent on random incidents")
    p.add_argument("--size", type=int, default=2, help="incidents per type (22 types)")
    p.add_argument("--start", type=int, default=7_000_000, help="first seed; use one nobody used before")
    p.add_argument("--official", action="store_true", help="the full protocol behind docs/BENCHMARK.md (about 4 minutes with --size 15)")
    p.add_argument("--save", help="write the full result to this file")
    p = add("usage", cmd_usage, "models, tokens and lookups over saved runs")
    p.add_argument("runs", nargs="?", default="runs")
    add("llm-check", cmd_llm_check, "test the optional language model")
    p = add("llm-trial", cmd_llm_trial, "measure how good the optional language model is; asks for the key, sends simulated data only")
    p.add_argument("--provider", default="gemini", choices=["gemini", "groq", "anthropic", "openai", "ollama", "custom"])
    p.add_argument("--model", help="default: the one with the most free requests a day")
    p.add_argument("--rounds", type=int, default=2, help="how many incidents of each of the 8 unknown kinds (default: 2)")
    p.add_argument("--start", type=int, default=9_700_000, help="first seed")
    p.add_argument("--out", default="runs")
    return ap


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):                    # Windows consoles often default to an old code page
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    a = parser().parse_args(argv or ["serve"])
    if not a.cmd:
        a = parser().parse_args(["serve", *argv])
    from .llm import LLMError
    try:
        a.fn(a)
    except (approval.GateError, SourceUnavailable, LLMError, FileNotFoundError) as e:
        raise SystemExit(f"Not possible: {e}") from None
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")


if __name__ == "__main__":
    main()
