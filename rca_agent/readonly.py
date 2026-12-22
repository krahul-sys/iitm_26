"""
Read-only enforcement. Four independent layers protect every system the agent touches:

1. Connectors expose read methods only (no write/update/delete API exists).
2. SQL guard: a single statement, it must start with SELECT / WITH / EXPLAIN, and DDL/DML keywords are rejected.
3. Database handle opened with SQLite `mode=ro` + `PRAGMA query_only=ON` (the engine itself refuses writes).
   For real systems, use read-only IAM roles (e.g. roles/bigquery.dataViewer, roles/logging.viewer).
4. Platform fingerprint: a SHA-256 of every file is taken before and after the investigation and must match.
Every call is written to an audit trail that goes into the report.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time

_ALLOWED = re.compile(r"^\s*(select|with|explain)\b", re.I)
_FORBIDDEN = re.compile(r"\b(insert|update|delete|drop|alter|create|attach|detach|vacuum|reindex|truncate|grant|revoke|merge|upsert|pragma)\b", re.I)


class ReadOnlyViolation(PermissionError):
    pass


def assert_read_only_sql(sql: str) -> None:
    s = sql.strip().rstrip(";")
    if ";" in s:
        raise ReadOnlyViolation("multiple statements are not allowed")
    if not _ALLOWED.match(s):
        raise ReadOnlyViolation(f"only SELECT/WITH/EXPLAIN allowed, got: {s[:40]!r}")
    if _FORBIDDEN.search(s):
        raise ReadOnlyViolation(f"write/DDL keyword rejected in: {s[:60]!r}")


class AuditTrail:
    def __init__(self):
        self.calls = []
        self.blocked = []

    def record(self, tool: str, args: dict, n_results: int, ms: float) -> str:
        cid = f"C{len(self.calls) + 1:03d}"
        self.calls.append({"call_id": cid, "tool": tool, "args": args, "mode": "READ", "results": n_results, "ms": round(ms, 1)})
        return cid

    def block(self, tool: str, args: dict, reason: str):
        self.blocked.append({"tool": tool, "args": args, "reason": reason})


class ReadOnlyDB:
    def __init__(self, path: str):
        uri = f"file:{os.path.abspath(path)}?mode=ro"
        self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.row_factory = sqlite3.Row

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        assert_read_only_sql(sql)
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:   # 'r' only — never w/a/+
        return f.read()


def fingerprint(root: str) -> str:
    h = hashlib.sha256()
    for d, _, files in sorted(os.walk(root)):
        for fn in sorted(files):
            p = os.path.join(d, fn)
            h.update(os.path.relpath(p, root).encode())
            with open(p, "rb") as f:
                h.update(f.read())
    return h.hexdigest()


class Timer:
    def __enter__(self):
        self.t = time.perf_counter()
        return self

    def __exit__(self, *a):
        self.ms = (time.perf_counter() - self.t) * 1000
