import os
import sqlite3
import tempfile

import pytest

from rca_agent.agent import RCAAgent
from rca_agent.readonly import ReadOnlyDB, ReadOnlyViolation, assert_read_only_sql, fingerprint
from rca_agent.simulator import SCENARIOS, generate


@pytest.fixture
def platform():
    d = tempfile.mkdtemp()
    truth = generate(d, "sql_defect", seed=11)
    return d, truth


@pytest.mark.parametrize("sql", ["DELETE FROM metrics", "UPDATE metrics SET value=0", "DROP TABLE metrics",
                                 "SELECT 1; DELETE FROM metrics", "INSERT INTO metrics VALUES (1,2,3,4)",
                                 "PRAGMA query_only=OFF", "ATTACH DATABASE 'x' AS y", "CREATE TABLE t(x)"])
def test_sql_guard_blocks_writes(sql):
    with pytest.raises(ReadOnlyViolation):
        assert_read_only_sql(sql)


def test_db_engine_refuses_writes_even_if_guard_bypassed(platform):
    d, _ = platform
    db = ReadOnlyDB(os.path.join(d, "platform.db"))
    with pytest.raises(sqlite3.OperationalError):
        db.conn.execute("DELETE FROM metrics")   # bypass guard on purpose -> engine still refuses
    db.close()


def test_tools_have_no_write_methods(platform):
    d, _ = platform
    a = RCAAgent(d, verbose=False)
    names = [n for n in dir(a.tools) if not n.startswith("_")]
    assert not [n for n in names if any(w in n.lower() for w in ("write", "update", "delete", "insert", "put", "post", "set_", "drop"))]


def test_investigation_leaves_platform_unchanged_and_cites_evidence(platform):
    d, truth = platform
    before = fingerprint(d)
    agent = RCAAgent(d, verbose=False)
    rep = agent.run()
    agent.close()
    assert fingerprint(d) == before
    assert rep["read_only_audit"]["platform_unchanged"]
    assert rep["citation_check"]["all_resolved"] and rep["citation_check"]["cited"] > 0
    assert rep["diagnosis"]["failure_class"] == truth["failure_class"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_each_failure_class(scenario):
    d = tempfile.mkdtemp()
    hits = 0
    for seed in range(3):
        tr = generate(d, scenario, seed=500 + seed)
        agent = RCAAgent(d, verbose=False)
        dg = agent.run()["diagnosis"]
        agent.close()
        hits += dg["failure_class"] == tr["failure_class"] or (tr["failure_class"] == "unknown" and dg["confidence_level"] == "LOW")
    assert hits >= 2
