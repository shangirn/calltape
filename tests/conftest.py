import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from calltape._transport import request

WINDOWS = sys.platform == "win32"
CALLTAPE = Path(sysconfig.get_path("scripts"), "calltape.exe" if WINDOWS else "calltape")
posix_only = pytest.mark.skipif(WINDOWS, reason="needs a POSIX feature such as fork or signals")


def kill(pid):
    """Kill a process at once, like kill -9."""
    if WINDOWS:
        os.kill(pid, signal.SIGTERM)  # TerminateProcess
    else:
        os.kill(pid, signal.SIGKILL)


def freeze(pid):
    if WINDOWS:
        import psutil

        psutil.Process(pid).suspend()
    else:
        os.kill(pid, signal.SIGSTOP)


def thaw(pid):
    if WINDOWS:
        import psutil

        psutil.Process(pid).resume()
    else:
        os.kill(pid, signal.SIGCONT)


class Trace:
    """The contents of a run database."""

    def __init__(self, source):
        db = source
        if isinstance(source, bytes):
            self.raw = source
            db = sqlite3.connect(":memory:")
            db.deserialize(source)
        db.row_factory = sqlite3.Row

        def rows(table, order):
            return [SimpleNamespace(**row) for row in db.execute(f"select * from {table} order by {order}")]
        (self.run,) = rows("runs", "id")
        self.processes = rows("processes", "id")
        self.funcs = {f.id: f for f in rows("functions", "id")}
        self.calls = {c.id: c for c in rows("calls", "start, id")}
        for c in self.calls.values():
            c.name = self.funcs[c.function].name
            c.args = json.loads(c.args)
            c.output = json.loads(c.output) if c.output else None
            c.via = [self.funcs[f].name for f in json.loads(c.via or "[]")]
            c.duration = c.end and c.end - c.start

    @property
    def names(self):
        return [c.name for c in self.calls.values()]

    def all(self, name):
        return [c for c in self.calls.values() if c.name == name]

    def one(self, name):
        (call,) = self.all(name)
        return call

    def tree(self, parent=None):
        return [(c.name, self.tree(c.id)) for c in self.calls.values() if c.parent == parent]


class Program:
    """A traced script in its own process, with its own collector."""

    def __init__(self, folder, project):
        self.folder, self.project = folder, project
        self.socket = f"{folder}/run.sock"
        self.started = []

    def write(self, source, files=None):
        for name, text in {"app.py": source, **(files or {})}.items():
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text))

    def env(self, **variables):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("CALLTAPE_")}
        return {**clean, "CALLTAPE_RUN": self.socket, "CALLTAPE_FOLDER": self.folder,
                "CALLTAPE_LINGER": "30", **variables}

    def start(self, *args, linger=30, **options):
        command = [CALLTAPE, "run", "--root", self.project]
        for name, value in options.items():
            for v in value if isinstance(value, list) else [value]:
                command += [f"--{name.replace('_', '-')}", v]
        return self.popen([*command, self.project / "app.py", *args], env=self.env(CALLTAPE_LINGER=str(linger)))

    def popen(self, command, **kw):
        p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, **kw)
        self.started.append(p)
        return p

    def run(self, *args, **options):
        p = self.start(*args, **options)
        out, err = p.communicate(timeout=60)
        return SimpleNamespace(stdout=out, stderr=err, returncode=p.returncode)

    def collectors(self):
        if WINDOWS:
            import psutil

            found = []
            for p in psutil.process_iter(["cmdline"]):
                command = p.info["cmdline"] or []
                # A virtual environment's python.exe starts the real one, which runs the collector.
                try:
                    if "calltape._collector" in command and any(c.startswith(self.folder) for c in command):
                        if all(child.name() == "conhost.exe" for child in p.children()):
                            found.append(p.pid)
                except psutil.NoSuchProcess:
                    pass
            return found
        out = subprocess.run(["pgrep", "-f", f"calltape._collector .*{self.folder}/"], capture_output=True, text=True)
        return [int(pid) for pid in out.stdout.split()]

    def calltape(self, *args):
        """Run a viewing command. Returns its output, or its error message if it failed."""
        p = subprocess.run([CALLTAPE, *args], env=self.env(), capture_output=True, text=True, timeout=60)
        assert "Traceback" not in p.stderr, p.stderr
        return p.stdout if p.returncode == 0 else f"{p.returncode} {p.stderr}"

    def wait_for_exit(self):
        for _ in range(500):
            if not self.collectors():
                return
            time.sleep(0.02)
        raise AssertionError("the collector did not exit")

    def trace(self, ended=True, db=None):
        if db:
            assert request(self.socket, "sync") == b"file"
            return Trace(sqlite3.connect(db))
        for _ in range(500):
            t = Trace(request(self.socket, "snapshot"))
            if t.run.ended or not ended:
                return t
            time.sleep(0.02)
        raise AssertionError("the run did not end")


@pytest.fixture
def program(tmp_path):
    folder = tempfile.mkdtemp(prefix="ct", dir=None if WINDOWS else "/tmp")  # socket paths must be short
    p = Program(folder, tmp_path / "project")
    yield p
    for started in p.started:
        started.kill()
        started.communicate()
    for pid in p.collectors():
        kill(pid)
    log = Path(folder, "run.log")
    text = log.read_text() if log.exists() else ""
    shutil.rmtree(folder)
    assert not text, text


@pytest.fixture
def trace(program):
    """Run a script that must succeed, and return what was recorded."""
    def run(source, mode="all", files=None, **options):
        program.write(source, files)
        for pid in program.collectors():
            kill(pid)
        Path(program.socket).unlink(missing_ok=True)
        p = program.run(mode=mode, **options)
        assert (p.returncode, p.stderr) == (0, "")
        t = program.trace() if program.collectors() else SimpleNamespace(names=[])
        t.stdout = p.stdout
        return t
    return run
