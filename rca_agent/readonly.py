"""Read-only enforcement. Five independent layers protect every system the agent looks at:

1. The connectors have read methods only. No write, update or delete method exists.
2. SQL guard: one statement, starting with SELECT / WITH / EXPLAIN, with no write keyword and no function
   that has side effects.
3. The database handle is opened read-only (`mode=ro` and `PRAGMA query_only`), so the engine itself refuses
   writes. On real systems this layer is a read-only IAM role, e.g. roles/bigquery.dataViewer.
4. Runtime guard: a Python audit hook watches this process while it investigates. Writing a file outside the
   output folder, starting a program or opening a network connection raises an error, whatever code tries it.
5. Proof: a SHA-256 fingerprint of every platform file, taken before and after, must match.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import sqlite3
import sys
import threading
import time
from urllib.parse import quote

# ------------------------------------------------------------------------------------ SQL guard
_ALLOWED = re.compile(r"^\s*(?:select|with|explain)\b", re.I)
_FORBIDDEN = re.compile(
    r"\b(?:insert|update|delete|drop|alter|create|attach|detach|vacuum|reindex|truncate|grant|revoke|merge|upsert|replace\s+into|"
    r"pragma|into|call|exec(?:ute)?|do|copy|unload|export|load|lock|set|reset|begin|commit|rollback|refresh)\b", re.I)
_SIDE_EFFECTS = re.compile(
    r"\b(?:load_extension|writefile|readfile|edit|fts3_tokenizer|pg_sleep|pg_read_file|pg_terminate_backend|pg_cancel_backend|lo_import|"
    r"lo_export|dblink\w*|setval|nextval|external_query|xp_\w+|sys_exec|benchmark|sleep)\s*\(", re.I)
_LITERALS = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|--[^\n]*|/\*.*?\*/", re.S)


class ReadOnlyViolation(PermissionError):
    """Something tried to change a system, or could have."""


def assert_read_only_sql(sql: str) -> None:
    if "/*!" in sql:
        raise ReadOnlyViolation("executable comments are not allowed")
    s = _LITERALS.sub(" '' ", sql).strip().rstrip(";").strip()
    if ";" in s:
        raise ReadOnlyViolation("only one statement is allowed")
    if not _ALLOWED.match(s):
        raise ReadOnlyViolation(f"only SELECT, WITH or EXPLAIN is allowed, got: {s[:40]!r}")
    bad = _FORBIDDEN.search(s) or _SIDE_EFFECTS.search(s)
    if bad:
        raise ReadOnlyViolation(f"'{bad.group(0).strip()}' is not allowed in a read-only query")


class QueryTimeout(TimeoutError):
    pass


class ReadOnlyDB:
    """SQLite handle that cannot write, with a time limit and a row limit on every query."""

    def __init__(self, path: str, timeout_s: float = 5.0, max_rows: int = 20000):
        self.timeout_s, self.max_rows = timeout_s, max_rows
        self.conn = sqlite3.connect(f"file:{quote(os.path.abspath(path).replace(os.sep, '/'), safe='/:~')}?mode=ro", uri=True, check_same_thread=False)
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.row_factory = sqlite3.Row

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        assert_read_only_sql(sql)
        deadline = time.monotonic() + self.timeout_s
        self.conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20_000)
        try:
            return [dict(r) for r in self.conn.execute(sql, params).fetchmany(self.max_rows)]
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e):
                raise QueryTimeout(f"query stopped after {self.timeout_s:g} s") from None
            raise
        finally:
            self.conn.set_progress_handler(None, 0)

    def close(self) -> None:
        self.conn.close()


def read_text(path: str, max_bytes: int = 64_000_000) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read(max_bytes)


# ------------------------------------------------------------------------------------ runtime guard
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_FILE_CHANGES = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.link", "os.symlink",
                 "os.truncate", "os.utime", "os.setxattr", "os.removexattr", "shutil.rmtree", "shutil.move", "shutil.copyfile",
                 "shutil.copymode", "shutil.copystat", "shutil.copytree", "shutil.chown"}
_PROGRAMS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile", "os.fork", "os.forkpty", "pty.spawn"}
_NETWORK = {"socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"}
_GIT_READS = {"log", "show", "rev-parse", "diff"}
_active = threading.local()
_installed = False


class RuntimeGuard:
    """`with RuntimeGuard(allow_write=[out]):` — inside the block this thread can read, and nothing else."""

    def __init__(self, allow_write=()):
        self.allow_write = [os.path.realpath(p) for p in allow_write]
        self.blocked: list[dict] = []
        self.checked = 0
        self._network_ok = False

    def __enter__(self):
        global _installed
        if not _installed:
            sys.addaudithook(_hook)          # an audit hook cannot be removed again, by design
            _installed = True
        self._outer = getattr(_active, "guard", None)
        _active.guard = self
        return self

    def __exit__(self, *exc):
        _active.guard = self._outer
        return False

    def network(self):
        """Open the network for the language-model call only."""
        guard = self

        class _Net:
            def __enter__(self):
                guard._network_ok = True

            def __exit__(self, *exc):
                guard._network_ok = False
                return False
        return _Net()

    # -- decisions
    def _may_write(self, path) -> bool:
        p = os.fsdecode(path) if isinstance(path, (str, bytes, os.PathLike)) else ""
        if "__pycache__" in p or p in (os.devnull, "nul", "NUL"):
            return True
        real = os.path.realpath(p)
        return any(real == a or real.startswith(a + os.sep) for a in self.allow_write)

    def _block(self, event: str, target) -> None:
        self.blocked.append({"event": event, "target": str(target)[:160]})
        raise ReadOnlyViolation(f"blocked by the runtime guard: {event} {str(target)[:160]}")

    def check(self, event: str, args) -> None:
        if event == "open":
            self.checked += 1
            path, mode, flags = args
            if isinstance(path, int) or path is None:
                return
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & _WRITE_FLAGS)
            if writes and not self._may_write(path):
                self._block("write", path)
        elif event == "sqlite3.connect":
            self.checked += 1
            if "mode=ro" not in str(args[0]):
                self._block("open database for writing", args[0])
        elif event in _FILE_CHANGES:
            self.checked += 1
            if not all(self._may_write(a) for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))):
                self._block(event, args[0])
        elif event in _PROGRAMS:
            self.checked += 1
            argv = args[1] if event == "subprocess.Popen" and len(args) > 1 else ()
            if not _is_git_read(argv):
                self._block("start program", argv or args[:1])
        elif event in _NETWORK and not self._network_ok:
            self.checked += 1
            self._block("network", args[-1] if args else "")


def _is_git_read(argv) -> bool:
    if isinstance(argv, str):                                 # Windows reports the whole command line as one string
        try:
            argv = [a.strip('"') for a in shlex.split(argv, posix=False)]
        except ValueError:
            return False
    argv = list(argv) if isinstance(argv, (list, tuple)) else []
    if not argv or re.split(r"[\\/]", str(argv[0]))[-1].lower() not in ("git", "git.exe"):
        return False
    rest = [a for i, a in enumerate(argv[1:], 1) if not str(a).startswith("-") and argv[i - 1] not in ("-C", "-c")]
    return bool(rest) and rest[0] in _GIT_READS and not any(str(a).startswith(("--output", "--ext-diff")) for a in argv)


def _hook(event, args):
    guard = getattr(_active, "guard", None)
    if guard is not None:
        guard.check(event, args)


# ------------------------------------------------------------------------------------ proof
def fingerprint(paths) -> str:
    """SHA-256 over every file (name and content) under the given files or folders."""
    h = hashlib.sha256()
    for root in ([paths] if isinstance(paths, str) else sorted(paths)):
        files = [root] if os.path.isfile(root) else [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs]
        for p in sorted(files):
            h.update(os.path.relpath(p, os.path.dirname(root)).replace(os.sep, "/").encode())
            with open(p, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
    return h.hexdigest()
