import os
import sqlite3
import stat
import threading
import time

import pytest
from conftest import CALLTAPE, WINDOWS, Trace, kill, posix_only
from test_collector import CRASH

from calltape import _store
from calltape._transport import request


@pytest.fixture
def db(tmp_path):
    return tmp_path / "traces.db"


def read(path):
    return Trace(sqlite3.connect(path))


@pytest.mark.parametrize("how", ["kill", "segv", "exit"])
def test_nothing_is_lost_in_a_crash(program, db, how):
    program.write(CRASH)
    program.run(how, "20000", db=db)
    program.wait_for_exit()
    assert not os.path.exists(f"{db}-wal")  # everything is in the one file
    t = read(db)
    assert t.run.dropped == 0
    assert [c.output for c in t.all("step")] == list(range(20000))
    assert (t.one("crash").status, t.one("crash").args) == ("interrupted", {"reason": "test"})
    assert t.processes[0].status == "crashed"


def test_file_is_private_and_collector_leaves_soon(program, db):
    program.write("def f(password): return password\nf('hunter2')")
    program.run(db=db, linger=1000)
    program.wait_for_exit()
    if not WINDOWS:  # there, a file gets the permissions of its folder
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
    assert not os.path.exists(program.socket)
    assert read(db).one("f").args == {"password": "[REDACTED]"}


def test_secret_arguments_are_not_in_the_file(program, db):
    program.write("def f(password, options): pass\nf('hunter2', {'token': 'hunter2'})")
    program.run("--password", "hunter2", db=db)
    program.wait_for_exit()
    assert b"hunter2" not in db.read_bytes()


def test_file_can_be_read_during_the_run(program, db):
    program.write("import sys\ndef f(x): return x\ndef main():\n f(1); print('ready', flush=True); sys.stdin.read()\nmain()")
    p = program.start(db=db)
    p.stdout.readline()
    for args in (["show", "--db", db], ["show"]):
        out = program.calltape(*args)
        assert "Run run: running" in out and "f(x=1) -> 1" in out and "main() RUNNING" in out
    p.communicate("", timeout=10)
    assert "main() -> None" in program.calltape("show", "--db", db)  # at once, without waiting


def test_file_in_use_is_waited_for(db):
    """SQLite does not wait by itself if another program is writing when a file changes to WAL mode."""
    writer = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    writer.execute("create table t (x)")
    ours = sqlite3.connect(db, isolation_level=None, timeout=10)
    writer.execute("begin immediate")
    timer = threading.Timer(0.3, writer.execute, ["commit"])
    timer.start()
    try:
        assert _store.use_wal(ours).fetchone() == ("wal",)
    finally:
        timer.join()
        writer.close()
        ours.close()


def test_runs_share_a_file(program, db):
    """Several programs write to one new file at the same time."""
    program.write("import sys\ndef f(n): return n\nfor i in range(3000): f(i)")
    env = program.env()
    del env["CALLTAPE_RUN"]
    programs = [program.popen([CALLTAPE, "run", "--root", program.project, "--db", db, program.project / "app.py"],
                              env=env) for _ in range(5)]
    for p in programs:
        assert p.communicate(timeout=60) == ("", "")
    program.wait_for_exit()
    lines = program.calltape("runs", "--db", db).splitlines()[1:]
    assert len(lines) == 5
    for line in lines:
        assert "finished" in line and "3,000" in line
        run = line.split()[0]
        assert f"Run {run}: finished, 3,000 calls" in program.calltape("show", run, "--db", db)
    assert "matches several runs" in program.calltape("show", lines[0][:4], "--db", db)


def test_child_processes_after_a_pause_continue_the_run(program, db):
    program.write("""
        import subprocess, sys, time, os
        for i in range(2):
            subprocess.run([sys.executable, os.path.dirname(__file__) + "/child.py"], check=True)
            time.sleep(2)
        """, files={"child.py": "def f(): pass\nf()"})
    program.run(db=db)
    program.wait_for_exit()
    t = read(db)
    assert t.names == ["f", "f"] and len(t.processes) == 2 and t.run.ended


@pytest.mark.parametrize("content", ["text", "other database", "newer version"])
def test_foreign_files_are_refused_and_unchanged(program, db, content):
    program.write("def f(): return 1\nprint(f())")
    if content == "text":
        db.write_text("precious notes\n" * 20)
    else:
        with sqlite3.connect(db) as c:
            c.execute("create table precious (x)")
            if content == "newer version":
                c.execute("pragma application_id = 0x63746170")
                c.execute("pragma user_version = 2")
        c.close()
    before = db.read_bytes()
    p = program.run(db=db)
    assert (p.returncode, p.stdout) == (2, "")
    assert ("another version" if content == "newer version" else "not a calltape file") in p.stderr
    assert program.calltape("show", "--db", db).startswith("1 calltape: ")
    assert db.read_bytes() == before
    assert os.listdir(db.parent).count("traces.db-journal") == 0


def test_file_that_cannot_be_created(program):
    program.write("def f(): return 1\nprint(f())")
    p = program.run(db="/nowhere/x.db")
    assert (p.returncode, p.stdout) == (2, "") and f"cannot write to {os.path.abspath('/nowhere/x.db')}" in p.stderr


@posix_only  # uses ulimit
def test_full_disk_continues_in_memory(program, db):
    program.write("""
        import sys
        def f(i, text): return i
        def main():
            f(0, "x" * 200)
            print("ready", flush=True)
            sys.stdin.readline()
            for i in range(1, 5000): f(i, "x" * 200)
            return "done"
        main()
        """)
    # A file size limit makes writes fail like a full disk does.
    command = 'ulimit -f 1000; exec "$@"'
    p = program.popen(["/bin/sh", "-c", command, "sh", CALLTAPE, "run", "--root", program.project, "--db", db,
                       program.project / "app.py"], env=program.env())
    assert p.stdout.readline() == "ready\n"
    assert request(program.socket, "sync") == b"file"  # store a call before the file is full
    assert p.communicate("\n", timeout=30) == ("", "") and p.returncode == 0
    t = program.trace()
    assert "writing to" in t.run.errors and t.run.dropped == 0
    assert t.one("main").output == "done"
    in_file = sqlite3.connect(db).execute("select count(*) from calls").fetchone()[0]
    assert in_file > 0
    in_memory = {c.args["i"] for c in t.all("f")}
    with sqlite3.connect(db) as c:
        saved = {int(o) for (o,) in c.execute("select output from calls where status = 'returned'")}
    assert saved | in_memory == set(range(5000))
    assert "the rest is in memory: calltape show run" in program.calltape("show", "--db", db)
    assert "Warning: writing to" in program.calltape("show")


def test_killed_collector_leaves_a_readable_file(program, db):
    program.write("import sys\ndef f(): return 1\nf(); print('ready', flush=True); sys.stdin.readline(); f()")
    p = program.start(db=db)
    p.stdout.readline()
    assert program.trace(ended=False, db=db).names == ["f"]
    kill(program.collectors()[0])
    p.communicate("\n", timeout=30)
    out = program.calltape("show", "--db", db)
    assert "collector stopped before the run ended" in out and "f() -> 1" in out
    assert "incomplete" in program.calltape("runs", "--db", db)


def test_locked_file_does_not_stall_the_program(program, db):
    program.write("import sys\ndef f(i): return i\nf(-1); print('ready', flush=True); sys.stdin.readline()\n"
                  "for i in range(1000): f(i)\nprint('done')")
    p = program.start(db=db)
    p.stdout.readline()
    assert program.trace(ended=False, db=db).names == ["f"]
    lock = sqlite3.connect(db, isolation_level=None)
    lock.execute("begin immediate")
    started = time.monotonic()
    out, err = p.communicate("\n", timeout=30)
    assert (out, err) == ("done\n", "") and time.monotonic() - started < 8  # the lock is retried for 10
    lock.execute("rollback")
    lock.close()
    program.wait_for_exit()
    assert len(read(db).calls) == 1001
