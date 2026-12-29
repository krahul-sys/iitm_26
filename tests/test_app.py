"""The commands and the console, used the way a person uses them."""
import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from rca_agent.console.server import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "rca_agent", "console", "web")


def cli(*args, cwd, ok=True, **env):
    r = subprocess.run([sys.executable, "-m", "rca_agent", *args], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": ROOT, **env})
    out = (r.stdout + r.stderr).decode("utf-8")
    assert (r.returncode == 0) == ok, out[-1500:]
    return out


def test_the_whole_way_on_the_command_line(tmp_path):
    cli("simulate", "--scenario", "sql_defect", "--seed", "3", "--out", "data", "--truth", "truth.json", cwd=tmp_path)
    assert "Ready." in cli("check-data", "data", cwd=tmp_path)
    assert "AWAITING HUMAN APPROVAL" in cli("investigate", "--data", "data", cwd=tmp_path)
    run = os.path.join("runs", os.listdir(tmp_path / "runs")[0])
    assert sorted(os.listdir(tmp_path / run)) == ["approval_package.json", "approval_package.md", "reasoning_trace.jsonl", "reasoning_trace.md"]
    assert "say why" in cli("decide", run, "send-back", "--by", "Asha Rao", cwd=tmp_path, ok=False)
    cli("decide", run, "send-back", "--by", "Asha Rao", "--comment", "look further back", cwd=tmp_path)
    assert "AWAITING HUMAN APPROVAL" in cli("rework", run, "--data", "data", cwd=tmp_path)
    second = next(os.path.join("runs", d) for d in os.listdir(tmp_path / "runs") if d.endswith("-r2"))
    assert "APPROVED by Asha Rao" in cli("decide", second, "approve", "--by", "Asha Rao", "--option", "F1=B", cwd=tmp_path)
    assert "Total (2 runs)" in cli("usage", "runs", cwd=tmp_path)


def test_demo_works_in_an_old_windows_code_page(tmp_path):
    """Windows consoles often use cp1252; the output must not crash on characters it lacks."""
    out = cli("demo", "--scenario", "column_renamed", "--seed", "2", "--hostile", "--no-input", cwd=tmp_path, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
    assert "What was really broken" in out


def test_llm_without_a_key_explains_itself(tmp_path):
    clean = {k: "" for k in ("RCA_LLM_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    assert "no model configured" in cli("llm-check", cwd=tmp_path, ok=False, **clean)


# ------------------------------------------------------------------------------- the console
@pytest.fixture(scope="module")
def console(tmp_path_factory):
    server = make_server(port=0, out=str(tmp_path_factory.mktemp("runs")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def ask(path, body=None, **headers):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(base + path, data, {**({"Content-Type": "application/json"} if data else {}), **headers})
        try:
            with opener.open(r, timeout=60) as answer:
                return answer.status, answer.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")
    yield ask
    server.shutdown()
    server.RequestHandlerClass.app.close()
    server.server_close()


def finish(console, sid):
    text = console(f"/api/runs/{sid}/events")[1]
    events = [(m[1], json.loads(m[2])) for m in re.finditer(r"event: (\w+)\ndata: (.*)\n\n", text)]
    assert events[-1][0] == "package", events[-1]
    return events


def test_console_from_break_to_approval(console):
    run = json.loads(console("/api/runs", {"scenario": "rate_limited", "seed": "12", "hostile": True})[1])
    sid = run["id"]
    events = finish(console, sid)
    kinds = {e["kind"] for name, e in events if name == "step"}
    assert {"stage", "thought", "call", "evidence", "hypothesis", "decision", "security", "gate"} <= kinds
    package = events[-1][1]["package"]
    assert json.loads(console(f"/api/runs/{sid}/series?asset={run['map']['alert']['asset']}")[1])["points"]
    assert console(f"/api/runs/{sid}/decide", {"decision": "approve", "by": "sherlock"})[0] == 400
    status, record = console(f"/api/runs/{sid}/decide", {"decision": "approve", "by": "Asha Rao"})
    assert status == 200 and json.loads(record)["carried_out"] is False
    assert json.loads(console(f"/api/runs/{sid}/answer")[1])["right"] is True
    assert json.loads(console(f"/api/runs/{sid}/files/approval_package.json")[1])["package_id"] == package["package_id"]
    assert json.loads(console(f"/api/runs/{sid}/files/decision.json")[1])["status"] == "APPROVED"


def test_console_send_back_makes_a_new_revision(console):
    sid = json.loads(console("/api/runs", {"scenario": "sql_defect", "seed": 4})[1])["id"]
    finish(console, sid)
    assert console(f"/api/runs/{sid}/rework", {})[0] == 400                              # not before it was sent back
    console(f"/api/runs/{sid}/decide", {"decision": "send_back", "by": "Asha Rao", "comment": "are you sure?"})
    again = json.loads(console(f"/api/runs/{sid}/rework", {"look_back": True})[1])["id"]
    assert finish(console, again)[-1][1]["package"]["revision"] == 2


def test_console_only_answers_its_own_page(console):
    assert console("/api/options", Host="evil.example")[0] == 403
    assert console("/api/runs", {"scenario": "sql_defect"}, Origin="http://evil.example")[0] == 403
    assert console("/api/runs/../../etc/passwd")[0] == 404 and console("/../server.py")[0] == 404 and console("/%2e%2e/server.py")[0] == 404
    assert console("/api/runs/none/events")[0] == 404


def test_the_page_loads_nothing_from_elsewhere(console):
    status, page = console("/")
    assert status == 200
    names = set(re.findall(r'(?:src|href)="([^"]+)"', page)) | set(re.findall(r"url\(([^)]+)\)", console("/style.css")[1]))
    for name in names:
        assert name.startswith("data:") or console("/" + name)[0] == 200, name
    script = open(os.path.join(WEB, "app.js"), encoding="utf-8").read()
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script and "eval(" not in script      # text from the platform is never treated as markup
    assert not re.findall(r"https?://(?!www\.w3\.org)", script + console("/style.css")[1])
