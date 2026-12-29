"""A small web server for the console. Standard library only, and only reachable from this computer."""
from __future__ import annotations

import json
import mimetypes
import os
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .. import approval, config
from ..benchmark import SOURCES
from ..connectors import SourceUnavailable
from ..simulator import SCENARIOS
from .session import NAMES, Session, stress_test

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
FILES = ("approval_package.json", "approval_package.md", "reasoning_trace.jsonl", "reasoning_trace.md", "decision.json")
KEEP = 12                                                                  # finished investigations kept in memory


class App:
    def __init__(self, out: str, data: str | None = None):
        self.out, self.data = out, data
        self.sessions: dict[str, Session] = {}
        self.lock = threading.Lock()

    def add(self, session: Session) -> Session:
        with self.lock:
            self.sessions[session.id] = session
            roots = [s.root for s in self.sessions.values()]
            for old in list(self.sessions.values())[:-KEEP]:
                if old.done and roots.count(old.root) == 1:
                    old.close()
                    del self.sessions[old.id]
        return session

    def get(self, sid: str) -> Session:
        if sid not in self.sessions:
            raise KeyError("this investigation is no longer in memory; its files are in the runs folder")
        return self.sessions[sid]

    def close(self):
        for s in self.sessions.values():
            s.close()


class Handler(BaseHTTPRequestHandler):
    server_version, protocol_version = "SherlockRCA", "HTTP/1.1"
    app: App

    def log_message(self, *args):
        pass

    # -- answers
    def _headers(self, status, kind, length=None, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        if length is not None:
            self.send_header("Content-Length", str(length))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()

    def _send(self, body: bytes, kind: str, status=HTTPStatus.OK, extra=()):
        self._headers(status, kind, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status=HTTPStatus.OK):
        self._send(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8", status)

    def _stream(self, items):
        """Server-sent events: one message per item, until the generator ends."""
        self.close_connection = True
        self._headers(HTTPStatus.OK, "text/event-stream; charset=utf-8", None, [("Connection", "close"), ("X-Accel-Buffering", "no")])
        try:
            for name, data in items:
                self.wfile.write(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionError):
            pass                                                           # the page was closed

    # -- only this computer, only this page
    def _allowed(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        local = self.server.server_address[0] in ("127.0.0.1", "::1", "localhost")
        if local and host not in ("127.0.0.1", "localhost", "::1"):
            return False                                                   # another site pointing its name at us
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == self.headers.get("Host")

    def do_GET(self):
        self._answer(self._get)

    do_HEAD = do_GET

    def do_POST(self):
        self._answer(self._post)

    def _answer(self, fn):
        try:
            if not self._allowed():
                return self._json({"error": "only the console page itself may ask"}, HTTPStatus.FORBIDDEN)
            fn(urlparse(self.path))
        except (approval.GateError, ValueError) as e:
            self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
        except (KeyError, FileNotFoundError, SourceUnavailable) as e:
            self._json({"error": str(e.args[0]) if e.args else "not found"}, HTTPStatus.NOT_FOUND)
        except (BrokenPipeError, ConnectionError):
            pass

    def _get(self, url):
        parts, query = url.path.strip("/").split("/"), {k: v[0] for k, v in parse_qs(url.query).items()}
        if parts[0] != "api":
            return self._file(os.path.join(WEB, *(parts if parts != [""] else ["index.html"])))
        if parts[1:] == ["options"]:
            return self._json({"scenarios": [{"id": s, "name": NAMES[s]} for s in (*SCENARIOS, "unknown_with_hint")], "sources": SOURCES, "llm": _model(), "version": config.VERSION, "settings": config.fingerprint(),
                               "own_data": bool(self.app.data)})
        if parts[1:] == ["stress"]:
            return self._stream(("row" if "scenario" in r else "total", r) for r in stress_test(int(query.get("start") or 0)))
        if parts[1] == "runs" and len(parts) >= 4:
            s, what = self.app.get(parts[2]), parts[3]
            if what == "events":
                return self._stream(self._follow(s))
            if what == "series":
                return self._json(s.series(query.get("asset") or s.map["alert"]["asset"], query.get("metric")))
            if what == "answer":
                return self._json(s.answer())
            if what == "files" and parts[4] in FILES and s.folder:
                with open(os.path.join(s.folder, parts[4]), "rb") as f:
                    kind = "application/json" if parts[4].endswith(".json") else "text/plain"
                    return self._send(f.read(), f"{kind}; charset=utf-8", extra=[("Content-Disposition", f"inline; filename={s.package['package_id']}_{parts[4]}")])
        raise KeyError("no such address")

    def _post(self, url):
        if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
            raise ValueError("send JSON")
        body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 100_000)) or b"{}")
        parts = url.path.strip("/").split("/")
        if parts == ["api", "runs"]:
            own = body.get("scenario") == "own_data"
            if own and not self.app.data:
                raise ValueError("start the console with --data to use your own data")
            seed = body.get("seed")
            body["seed"] = int(seed) if str(seed or "").strip().isdigit() else None
            return self._start(Session(self.app.out, body, self.app.data if own else None))
        if len(parts) == 4 and parts[:2] == ["api", "runs"]:
            s = self.app.get(parts[2])
            if parts[3] == "decide":
                return self._json({**s.decide(body), "folder": s.folder})
            if parts[3] == "rework":
                if not s.record or s.record["decision"] != "send_back":
                    raise approval.GateError("only a package that was sent back can be looked at again")
                rule_out = [f["diagnosis"]["playbook"] for f in s.package["faults"] if f["diagnosis"]["playbook"]] if body.get("rule_out") else []
                request = approval.rework_request(s.package, s.record, rule_out, 48 if body.get("look_back") else None)
                return self._start(Session(self.app.out, s.options, platform=s, rework=request))
        raise KeyError("no such address")

    def _start(self, session):
        self.app.add(session)
        self._json({"id": session.id, "map": session.map, "options": session.options}, HTTPStatus.CREATED)

    @staticmethod
    def _follow(s: Session):
        sent = 0
        while True:
            with s.changed:
                s.changed.wait_for(lambda: len(s.events) > sent or s.done, timeout=15)
                batch, done = s.events[sent:], s.done
            for e in batch:
                yield "step", e
            sent += len(batch)
            if done and sent >= len(s.events):
                break
            if not batch:
                yield "wait", {}
        if s.error:
            yield "failed", {"error": s.error}
        else:
            yield "package", {"package": s.package, "seconds": round(s.seconds, 3), "folder": s.folder}

    def _file(self, path):
        path = os.path.realpath(path)
        if not path.startswith(os.path.realpath(WEB) + os.sep) or not os.path.isfile(path):
            raise KeyError("no such file")
        kind = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".woff2": "font/woff2", ".svg": "image/svg+xml"}.get(os.path.splitext(path)[1]) or mimetypes.guess_type(path)[0]
        with open(path, "rb") as f:
            self._send(f.read(), f"{kind or 'application/octet-stream'}{'; charset=utf-8' if (kind or '').startswith('text/') else ''}")


def _model():
    """Is a language model set up? Only its name is told, never the key."""
    from ..llm import Client, LLMError
    try:
        c = Client.from_env()
        return {"provider": c.provider, "model": c.model}
    except LLMError:
        return None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"                                  # on Windows this would let two consoles share one port


def make_server(host="127.0.0.1", port=8765, out="runs", data=None) -> Server:
    handler = type("Handler", (Handler,), {"app": App(out, data)})
    for p in [port, *range(port + 1, port + 20), 0]:                       # the next free port, if this one is taken
        try:
            return Server((host, p), handler)
        except OSError:
            if p == 0:
                raise


def serve(host="127.0.0.1", port=8765, out="runs", data=None, open_browser=True):
    server = make_server(host, port, out, data)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{server.server_address[1]}/"
    print(f"Sherlock-RCA {config.VERSION}\nThe console is open at {url}\nStop it with Ctrl+C.")
    if open_browser:
        threading.Timer(0.4, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        server.RequestHandlerClass.app.close()
