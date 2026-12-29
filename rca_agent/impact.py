"""How bad is it? Which tables and dashboards are affected, how many rows are missing or extra, what happens if
nobody acts, and whether the data can still be recovered. Every number comes from a lookup and is cited.
"""
from __future__ import annotations

from .detect import expected_total, next_hours, survey
from .timeutil import hours_between


def assess(case, fault, diagnosis) -> dict:
    line, tools, ledger = case.lineage, case.tools, case.ledger
    below = [n for n in [fault.table, *line.descendants(fault.table)] if line.is_(n, "table")]
    survey(case, [n for n in below if not any(k[0] == n for k in case.seen)])        # also look beyond the asset that raised the alert
    hit = line.in_order(n for n in below if n in case.onsets)
    if fault.table not in hit:
        hit.insert(0, fault.table)

    tables = []
    for n in hit:
        a, rows = case.anomaly(n, "row_count"), case.seen.get((n, "row_count"))
        entry = {"asset": n, "tier": line.meta(n).get("tier"), "owner": line.meta(n).get("owner"), "since": case.onsets.get(n, fault.onset)}
        if a and rows:
            actual, expected, hours = expected_total(a, rows)
            entry.update(rows=round(actual), rows_expected=round(expected), hours=hours, share=round(actual / expected, 4) if expected else None)
            word = "missing" if actual < expected else "too many"
            entry["evidence"] = ledger.add("recommend", rows, f"{n} recorded {actual:,.0f} rows since {a.onset} instead of about {expected:,.0f} ({abs(expected - actual):,.0f} {word})",
                                           ts=a.onset, quotes=[a.onset]).id
        else:
            other = case.anomalies.get(n)
            if other:
                entry["note"] = other[0].describe()
        tables.append(entry)

    boards = [c for n in hit for c in line.children(n) if line.is_(c, "dashboard")]
    boards = list(dict.fromkeys(boards))
    worst = min((t for t in tables if t.get("rows_expected")), key=lambda t: (t["tier"] or 9, -abs(t["rows_expected"] - t["rows"])), default=None)
    waiting = "The affected tables stay wrong until someone acts."
    if worst:
        ahead = next_hours(case.seen[worst["asset"], "row_count"], "row_count", case.as_of, 24)
        off = abs(1 - (worst["share"] or 0)) * ahead
        waiting = f"In the next 24 hours about {off:,.0f} more rows will be {'missing from' if worst['rows'] < worst['rows_expected'] else 'wrongly added to'} {worst['asset']}."
    return {"from": fault.onset, "to": case.as_of, "hours": max(1, round(hours_between(fault.onset, case.as_of)) + 1), "tables": tables, "dashboards": boards,
            "owners": sorted({t["owner"] for t in tables if t.get("owner")}), "if_nothing_is_done": waiting, "recoverable": _recoverable(case, fault, diagnosis)}


def _recoverable(case, fault, diagnosis) -> dict:
    """Is the data lost for good, or can it be rebuilt?"""
    line = case.lineage
    klass = diagnosis["failure_class"]
    if klass == "data_quality":
        return {"how": "resend", "text": f"The records arrived damaged. {fault.source or 'The source'} has to send them again; everything built from them can then be rebuilt."}
    if fault.source:
        return {"how": "reload", "text": f"The missing hours never reached {fault.table}. They have to be loaded again from {fault.source}, as long as the source still keeps them."}
    inputs = [p for p in line.parents(fault.table) if p not in case.onsets]
    if inputs:
        rows = [case.seen[p, "row_count"] for p in inputs if (p, "row_count") in case.seen]
        clue = case.ledger.add("recommend", rows or [case.tools.lineage()], f"The input of {fault.table} ({', '.join(inputs)}) is complete, so nothing is lost for good")
        verb, them = ("is", "it") if len(inputs) == 1 else ("are", "them")
        return {"how": "rebuild", "text": f"Nothing is lost for good: {', '.join(inputs)} {verb} complete, so {fault.table} can be rebuilt from {them}.", "evidence": clue.id}
    return {"how": "rebuild", "text": f"{fault.table} can be rebuilt once its inputs are complete again."}
