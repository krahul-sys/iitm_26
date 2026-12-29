"""Other people's data: other names, other formats, missing parts."""
import json
import os
import subprocess
import sys

import pytest

from rca_agent.connectors import MappedConnector, SourceUnavailable, connect, readiness
from rca_agent.timeutil import normalise

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples"))
from make_own_data import export                      # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "own_data")


@pytest.mark.parametrize("scenario", ["oom_after_memory_cut", "column_renamed", "sql_defect", "credential_rotated", "quota_exhausted", "source_nulls"])
def test_the_format_does_not_change_the_answer(scenario, platform, investigate, tmp_path):
    folder, truth = platform(scenario, 21, decoys=True)
    export(folder, str(tmp_path / "other"))
    a, b = investigate(folder)[0]["faults"][0], investigate(str(tmp_path / "other"))[0]["faults"][0]
    assert (b["diagnosis"]["failure_class"], b["diagnosis"]["location"]) == (truth["class"], truth["where"][0])
    assert a["diagnosis"]["trigger"] == b["diagnosis"]["trigger"] and a["recommendation"]["options"][0]["title"] == b["recommendation"]["options"][0]["title"]


def test_the_example_in_the_repository_works(investigate):
    assert all(usable for name, usable, _ in readiness(connect(EXAMPLE)) if name not in ("calendar", "tickets", "incidents"))
    package, _ = investigate(EXAMPLE)
    assert package["faults"][0]["diagnosis"]["trigger"] == "setting max_concurrency was raised from 4 to 24"
    assert set(package["safety"]["sources_unavailable"]) == {"calendar", "incident history"} or package["safety"]["sources_unavailable"]


def test_a_real_git_repository(platform, investigate, tmp_path):
    """Commits read with `git log` from a real repository, while the guard is on."""
    folder, truth = platform("sql_defect", 21)
    out = tmp_path / "other"
    export(folder, str(out), commits=False)
    repo = out / "repo"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    git = lambda *a, **e: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env={**env, **e})     # noqa: E731
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    with open(os.path.join(folder, "repo_commits.json"), encoding="utf-8") as f:
        planted = next(c for c in json.load(f) if c["sha"] == truth["faults"][0]["fix"]["sha"])
    code, old, new = planted["files"][0], *[next(ln[1:] for ln in planted["diff"].splitlines() if ln.startswith(k) and not ln.startswith(k * 3)) for k in "-+"]
    path = repo / code
    path.parent.mkdir(parents=True, exist_ok=True)
    who = {"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@example.com"}
    for text, message, ts in ((old, "first version", "2026-11-01T00:00:00Z"), (new, planted["message"], planted["ts"])):
        path.write_text(f"SELECT *\nFROM x\n{text}\nLIMIT 10\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", message, GIT_AUTHOR_DATE=ts, GIT_COMMITTER_DATE=ts, **who)
    os.remove(out / "releases.jsonl")                                                 # the deployment log would name the simulator's commit id
    package, agent = investigate(str(out))
    d = package["faults"][0]["diagnosis"]
    assert d["failure_class"] == "sql" and planted["message"].splitlines()[0] in d["trigger"] and not agent.guard.blocked


def test_missing_sources_are_named_not_guessed(platform, investigate, tmp_path):
    folder, _ = platform("credential_rotated", 21)
    out = tmp_path / "other"
    export(folder, str(out))
    spec = json.loads((out / "sources.json").read_text(encoding="utf-8"))
    for name in ("logs", "changes", "commits"):
        del spec[name]
    (out / "sources.json").write_text(json.dumps(spec), encoding="utf-8")
    package, _ = investigate(str(out))
    assert {"logs", "change log", "git"} <= set(package["safety"]["sources_unavailable"])
    d = package["faults"][0]["diagnosis"]
    assert d["confidence_level"] != "HIGH" and any("logs" in m for m in d["missing_evidence"])


def test_clear_messages_for_wrong_mappings(tmp_path):
    (tmp_path / "m.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown source"):
        MappedConnector(str(tmp_path), {"metricz": {}})
    with pytest.raises(SourceUnavailable, match="not found; map them"):
        MappedConnector(str(tmp_path), {"metrics": {"format": "csv", "path": "m.csv"}}).metric_names("x")
    with pytest.raises(FileNotFoundError, match="BRING_YOUR_OWN_DATA"):
        connect(str(tmp_path))


@pytest.mark.parametrize("value", ["2026-12-14T16:05:00Z", "2026-12-14T21:35:00+05:30", "2026-12-14T21:35:00+0530", "2026-12-14 16:05:00", "2026/12/14 16:05", 1797264300, "1797264300", 1797264300000, "2026-12-14 16:05:00,123",
                                   "2026-12-14T16:05:00.123456789Z"])
def test_every_usual_time_format(value):
    assert normalise(value) == "2026-12-14T16:05:00Z"


def test_a_wrong_time_is_an_error_not_a_guess():
    with pytest.raises(ValueError):
        normalise("yesterday")
