"""Platform layouts: which tables, jobs and dashboards exist and what feeds what.

`classic` is the 12-asset layout used in demos. `random_layout` invents a new platform for every seed:
different sources, layer names, job names, file layout, config style, owners, sizes and joins. The agent is
never told which layout it is looking at.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

# name, id column, other key columns, kind of source
ENTITIES = [
    ("orders", "order_id", ["customer_id", "amount"], "api"), ("payments", "payment_id", ["order_id", "amount"], "api"),
    ("shipment_events", "event_id", ["shipment_id", "status"], "stream"), ("package_scans", "scan_id", ["shipment_id", "hub_id"], "stream"),
    ("invoices", "invoice_id", ["account_id", "amount"], "files"), ("customs_entries", "entry_id", ["shipment_id", "duty_amount"], "api"),
    ("routes", "route_id", ["vehicle_id", "distance_km"], "api"), ("returns", "return_id", ["order_id", "reason_code"], "api"),
    ("inventory", "sku_id", ["hub_id", "quantity"], "files"), ("driver_shifts", "shift_id", ["driver_id", "hub_id"], "api"),
    ("delivery_attempts", "attempt_id", ["shipment_id", "result_code"], "stream"), ("tariffs", "tariff_id", ["zone_id", "rate"], "files"),
]
MARTS = ["fct_revenue", "fct_on_time_delivery", "fct_hub_throughput", "fct_cost_per_package", "fct_returns_rate", "fct_invoice_aging",
         "fct_network_load", "dim_customer_daily"]
BOARDS = ["exec_overview", "ops_control_tower", "finance_close", "customer_eta", "sla_report", "network_health"]
STYLES = [
    {"layers": ("raw", "stg", "int", "mart", "dash"), "job": ("ingest_{e}", "transform_{l}_{e}", "build_{e}"),
     "code": ("ingestion/{e}_ingest.py", "transforms/{l}_{e}.{x}", "transforms/{e}.{x}"),
     "keys": {"memory": ("executor_memory_gb", 8), "concurrency": ("max_concurrency", 4), "credential": "credential_ref",
              "schedule": ("schedule", "0 * * * *", "paused")}},
    {"layers": ("bronze", "silver", "silver_joined", "gold", "bi"), "job": ("{e}_ingestion_dag", "{e}_{l}_dag", "{e}_dag"),
     "code": ("dags/{e}/load.py", "models/{l}/{e}.{x}", "models/{l}/{e}.{x}"),
     "keys": {"memory": ("worker_memory_mb", 8192), "concurrency": ("parallelism", 6), "credential": "secret_version",
              "schedule": ("schedule_interval", "@hourly", "None")}},
    {"layers": ("landing", "clean", "enriched", "core", "report"), "job": ("etl-{e}-load", "etl-{e}-{l}", "etl-{e}"),
     "code": ("src/extract/{e}.py", "src/{l}/{e}.{x}", "sql/{e}.{x}"),
     "keys": {"memory": ("mem_limit_gib", 12), "concurrency": ("threads", 8), "credential": "service_account_key",
              "schedule": ("cron", "5 * * * *", "0 5 * * 0")}},
]
CLASSIC_STYLE = STYLES[0]


@dataclass
class Layout:
    nodes: dict = field(default_factory=dict)
    edges: list = field(default_factory=list)
    style: dict = field(default_factory=dict)

    def children(self, n):
        return [b for a, b in self.edges if a == n]

    def parents(self, n):
        return [a for a, b in self.edges if b == n]

    def _walk(self, n, step):
        out, todo = [], [n]
        while todo:
            for x in step(todo.pop(0)):
                if x not in out:
                    out.append(x)
                    todo.append(x)
        return out

    def descendants(self, n):
        return self._walk(n, self.children)

    def ancestors(self, n):
        return self._walk(n, self.parents)

    def tables(self):
        return [n for n, m in self.nodes.items() if m["type"] == "table"]

    def ingestion(self, *kinds):
        """Tables loaded straight from a source (of the given kind)."""
        return [n for n in self.tables() for p in self.parents(n) if self.nodes[p]["type"] == "source" and (not kinds or self.nodes[p]["kind"] in kinds)]

    def transforms(self, ext=None):
        return [n for n in self.tables() if n not in self.ingestion() and (not ext or self.nodes[n]["code"].endswith(ext))]

    def source_of(self, n):
        return next((p for p in self.parents(n) if self.nodes[p]["type"] == "source"), None)

    def reports(self):
        """Tables that feed a dashboard, most important first. These are what a platform usually monitors."""
        return sorted((n for n in self.tables() if any(self.nodes[c]["type"] == "dashboard" for c in self.children(n))),
                      key=lambda n: (self.nodes[n]["tier"], n))


def _source(entity, kind):
    system = {"api": f"REST API ({entity})", "stream": f"Pub/Sub topic {entity}", "files": f"SFTP drop ({entity})"}[kind]
    return {"type": "source", "kind": kind, "system": system, "host": f"{entity.replace('_', '-')}.partner.example", "tier": 3}


def _table(entity, columns, job, code, owner, tier, rows, weekend):
    return {"type": "table", "system": "BigQuery", "tier": tier, "job": job, "code": code, "owner": owner,
            "key_columns": columns, "_rows": rows, "_weekend": weekend}


def classic() -> Layout:
    lay = Layout(style=CLASSIC_STYLE)
    n = lay.nodes
    n["src.orders_api"] = _source("orders", "api")
    n["src.payments_api"] = _source("payments", "api")
    n["src.events_stream"] = _source("shipment-events", "stream")

    def t(name, cols, job, code, owner, tier, rows, weekend=0.78):
        n[name] = _table(name, cols, job, code, owner, tier, rows, weekend)
    t("raw.orders", ["order_id", "customer_id", "amount"], "ingest_orders", "ingestion/orders_ingest.py", "team-orders", 2, 12000)
    t("raw.payments", ["payment_id", "order_id", "amount"], "ingest_payments", "ingestion/payments_ingest.py", "team-payments", 2, 11000)
    t("raw.events", ["event_id", "order_id", "status"], "ingest_events", "ingestion/events_ingest.py", "team-logistics", 2, 30000)
    t("stg.orders", ["order_id", "customer_id", "amount"], "transform_stg_orders", "transforms/stg_orders.sql", "team-orders", 2, 11800)
    t("stg.payments", ["payment_id", "order_id", "amount"], "transform_stg_payments", "transforms/stg_payments.py", "team-payments", 2, 10900)
    t("mart.fct_revenue", ["order_id", "revenue"], "build_fct_revenue", "transforms/fct_revenue.sql", "team-finance-data", 1, 10500)
    t("mart.fct_shipments", ["order_id", "ship_status"], "build_fct_shipments", "transforms/fct_shipments.py", "team-logistics", 2, 11500)
    n["dash.exec_revenue"] = {"type": "dashboard", "system": "Looker", "tier": 1, "owner": "team-finance-data"}
    n["dash.ops_shipments"] = {"type": "dashboard", "system": "Looker", "tier": 2, "owner": "team-logistics"}
    lay.edges = [("src.orders_api", "raw.orders"), ("src.payments_api", "raw.payments"), ("src.events_stream", "raw.events"),
                 ("raw.orders", "stg.orders"), ("raw.payments", "stg.payments"), ("stg.orders", "mart.fct_revenue"),
                 ("stg.payments", "mart.fct_revenue"), ("stg.orders", "mart.fct_shipments"), ("raw.events", "mart.fct_shipments"),
                 ("mart.fct_revenue", "dash.exec_revenue"), ("mart.fct_shipments", "dash.ops_shipments")]
    return lay


def random_layout(r: random.Random) -> Layout:
    style = r.choice(STYLES)
    raw, stg, joined, mart, dash = style["layers"]
    lay, leaves = Layout(style=style), []

    def add(name, entity, cols, kind, tier, rows, weekend, ext):
        layer = name.split(".")[0]
        job, code = style["job"][kind].format(e=entity, l=layer), style["code"][kind].format(e=entity, l=layer, x=ext)
        lay.nodes[name] = _table(name, cols, job, code, f"team-{entity.split('_')[-1]}", tier, rows, weekend)

    chosen = r.sample(ENTITIES, r.randint(3, 6))
    if not any(e[3] == "api" for e in chosen):
        chosen[0] = ENTITIES[0]
    for i, (e, key, cols, kind) in enumerate(chosen):
        src = f"src.{e}"
        lay.nodes[src] = _source(e, kind)
        rows, weekend = int(10 ** r.uniform(3.0, 4.7)), r.uniform(0.5, 0.95)
        add(f"{raw}.{e}", e, [key, *cols], 0, 2, rows, weekend, "py")
        lay.edges.append((src, f"{raw}.{e}"))
        leaf = f"{raw}.{e}"
        if i < 2 or r.random() < 0.8:
            ext = "sql" if i == 0 else "py" if i == 1 else r.choice(["sql", "py"])     # at least one of each
            add(f"{stg}.{e}", e, [key, *cols], 1, 2, int(rows * 0.97), weekend, ext)
            lay.edges.append((leaf, f"{stg}.{e}"))
            leaf = f"{stg}.{e}"
        leaves.append((leaf, e, key, cols, rows, weekend))
    if len(leaves) >= 4 and r.random() < 0.5:                                           # an extra joined layer
        a, b = leaves.pop(0), leaves.pop(0)
        name = f"{joined}.{a[1]}_with_{b[1]}"
        add(name, f"{a[1]}_with_{b[1]}", [a[2], *a[3]], 1, 2, int(a[4] * 0.95), a[5], r.choice(["sql", "py"]))
        lay.edges += [(a[0], name), (b[0], name)]
        leaves.insert(0, (name, a[1], a[2], a[3], a[4], a[5]))
    marts = r.sample(MARTS, r.randint(2, 4))
    unused = list(leaves)
    for i, m in enumerate(marts):
        picks = [unused.pop(0)] if unused else [r.choice(leaves)]
        others = [x for x in leaves if x not in picks]
        picks += r.sample(others, min(len(others), r.randint(1, 2)))
        if i == len(marts) - 1:
            picks += [u for u in unused if u not in picks]
        name, lead = f"{mart}.{m}", picks[0]
        add(name, m, [lead[2], lead[3][0]], 2, 1 if i == 0 else 2, int(lead[4] * r.uniform(0.7, 0.95)), lead[5], "sql" if i % 2 == 0 else "py")
        lay.edges += [(p[0], name) for p in picks]
        unused = [u for u in unused if u not in picks]
    boards = r.sample(BOARDS, len(marts))
    for i, (m, b) in enumerate(zip(marts, boards)):
        lay.nodes[f"{dash}.{b}"] = {"type": "dashboard", "system": "Looker", "tier": 1 if i == 0 else 2, "owner": lay.nodes[f"{mart}.{m}"]["owner"]}
        lay.edges.append((f"{mart}.{m}", f"{dash}.{b}"))
    lay.edges = list(dict.fromkeys(lay.edges))
    return lay
