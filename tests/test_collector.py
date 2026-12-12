import os
import signal
import sys
import time
from pathlib import Path

import pytest

from calltape import _session, _transport
from calltape._transport import request

CRASH = """
    import ctypes, os, signal, sys
    def step(i): return i
    def crash(reason):
        if sys.argv[1] == "segv": ctypes.string_at(0)
        if sys.argv[1] == "exit": os._exit(5)
        if sys.argv[1] == "raise": raise SystemExit(6)
        os.kill(os.getpid(), signal.SIGKILL)
    def main():
        for i in range(int(sys.argv[2])): step(i)
        crash("test")
    main()
    """


@pytest.mark.parametrize("count", [0, 1, 20_000])
@pytest.mark.parametrize("how, code", [("kill", -9), ("segv", -signal.SIGSEGV), ("exit", 5)])
def test_nothing_is_lost_in_a_crash(program, how, code, count):
    program.write(CRASH)
    assert program.run(how, str(count)).returncode == code
    t = program.trace()
    steps = t.all("step")
    assert t.run.dropped == 0
    assert [c.output for c in steps] == list(range(count))
    assert {c.status for c in steps} <= {"returned"}
    assert (t.one("crash").status, t.one("crash").args) == ("interrupted", {"reason": "test"})
    assert t.one("main").status == "interrupted"
    assert t.processes[0].status == "crashed"


def test_normal_exit(program):
    program.write(CRASH)
    assert program.run("raise", "2").returncode == 6
    t = program.trace()
    assert t.one("main").status == "raised"
    assert t.processes[0].status == "finished"
    assert t.run.python == sys.version.split()[0]
    assert abs(t.one("main").start - time.time_ns()) < 60e9
    assert t.run.started <= t.one("main").start <= t.run.ended


FAULT = """
    import os, signal, sys, time
    def step(i): return i
    step(0)
    print("ready", flush=True); sys.stdin.readline()
    print(sum(step(i) for i in range(30000)))
    sys.exit(7)
    """


@pytest.mark.parametrize("sig", [signal.SIGSTOP, signal.SIGKILL])
def test_collector_fault_does_not_affect_the_program(program, sig):
    program.write(FAULT)
    p = program.start()
    assert p.stdout.readline() == "ready\n"
    (pid,) = program.collectors()
    os.kill(pid, sig)
    started = time.monotonic()
    out, err = p.communicate("\n", timeout=60)
    assert (p.returncode, out) == (7, "449985000\n")
    assert time.monotonic() - started < 30  # not a wait for each of the 30,000 calls
    if sig == signal.SIGKILL:
        assert err.count("tracing stopped") == 1
    else:
        os.kill(pid, signal.SIGCONT)
        t = program.trace()
        # The program could not say how much it dropped, so it must have warned instead.
        assert "may not be recorded" in err
        assert t.processes[0].status != "finished"
        assert 0 < len(t.all("step")) < 30001


def test_small_socket_buffers_lose_nothing(program):
    """Linux gives sockets much less room than macOS."""
    program.write("""
        from calltape import _transport
        _transport.BUFFER = 1 << 14
        def f(i): return i
        for i in range(100_000): f(i)
        """)
    assert program.run().returncode == 0
    t = program.trace()
    assert t.run.dropped == 0 and len(t.calls) == 100_000


def test_interrupt_during_a_wait_keeps_the_stream_intact(program):
    program.write("""
        import signal, time
        from calltape import _transport
        _transport.BUFFER = 1 << 13
        def stop(*a): raise TimeoutError("from the program")
        def f(i, text): return i
        f(0, "")
        signal.signal(signal.SIGALRM, stop)
        for n in range(200):
            try:
                signal.setitimer(signal.ITIMER_REAL, 0.003)
                while True: f(n, "x" * 1500)
            except TimeoutError as e: assert str(e) == "from the program"
        """)
    p = program.run()
    assert (p.returncode, p.stderr) == (0, "")
    t = program.trace()
    assert t.run.errors is None
    statuses = [c.status for c in t.calls.values()]
    assert set(statuses) - {"interrupted"} == {"returned", "raised"}
    assert statuses.count("interrupted") <= 2  # an alarm at the very end of a callback


@pytest.mark.parametrize("error", ["ValueError", "TimeoutError", "KeyboardInterrupt", "RuntimeError"])
def test_exceptions_from_signal_handlers_reach_the_program(program, error):
    program.write(f"""
        import signal
        def stop(*a): raise {error}("alarm")
        def f(data): return data
        data = [{{"a": list(range(20))}}] * 5
        f(data)
        signal.signal(signal.SIGALRM, stop)
        for n in range(300):
            try:
                signal.setitimer(signal.ITIMER_REAL, 0.0005)
                while True: f(data)
            except {error} as e: assert str(e) == "alarm"
        print("ok")
        """)
    p = program.run()
    assert (p.returncode, p.stdout, p.stderr) == (0, "ok\n", "")
    assert program.trace().run.errors is None


def test_interrupted_start_is_tried_again(program):
    """An alarm goes off while the first traced call is starting the collector."""
    program.write("""
        import signal
        def stop(*a): raise TimeoutError
        def f(i): return i
        signal.signal(signal.SIGALRM, stop)
        for n in range(60):
            try:
                signal.setitimer(signal.ITIMER_REAL, 0.0002 + n * 0.0005)
                while True: f(n)
            except TimeoutError: pass
        f("last")
        """)
    p = program.run()
    assert (p.returncode, p.stderr) == (0, "")
    assert list(program.trace().calls.values())[-1].args == {"i": "last"}


def test_ends_survive_a_full_socket(program):
    """Calls that started before the socket filled up must still get their result."""
    program.write("""
        import sys, time
        def noise(i): return i
        def outer():
            print("ready", flush=True); sys.stdin.readline()
            for i in range(30000): noise(i)
            return "done"
        outer()
        print("filled", flush=True); sys.stdin.readline(); time.sleep(0.5)
        noise(-1)
        """)
    p = program.start()
    p.stdout.readline()
    (pid,) = program.collectors()
    os.kill(pid, signal.SIGSTOP)
    started = time.monotonic()
    p.stdin.write("\n")
    p.stdin.flush()
    assert p.stdout.readline() == "filled\n"
    assert time.monotonic() - started < 30  # waits once, not for every call
    os.kill(pid, signal.SIGCONT)
    p.communicate("\n", timeout=30)
    t = program.trace()
    assert t.run.dropped > 0 and t.run.errors is None
    assert t.one("outer").output == "done"
    assert t.all("noise")[-1].args == {"i": -1}
    assert {c.status for c in t.calls.values()} == {"returned"}


def test_collector_that_cannot_start(program):
    program.write("def f(): return 1\nprint(f())")
    Path(program.socket).mkdir()
    p = program.run()
    assert (p.returncode, p.stdout) == (0, "1\n")
    assert p.stderr.count("tracing stopped") == 1


def test_no_traced_call_starts_no_collector(program):
    program.write("import json; print(json.dumps(1))")
    assert program.run().stdout == "1\n"
    assert not program.collectors()
    assert not os.path.exists(program.socket)


def test_fork(program):
    program.write("""
        import os
        def work(n): return n
        def child(): return work("child")
        def parent():
            pid = os.fork()
            if not pid:
                child()
                os._exit(0)
            os.waitpid(pid, 0)
            return work("parent")
        parent()
        """)
    p = program.run()
    assert (p.returncode, p.stderr) == (0, "")
    t = program.trace()
    main, forked = t.processes
    assert forked.parent_pid == main.pid
    assert (main.status, forked.status) == ("finished", "exited")
    assert t.tree() == [("parent", [("work", [])]), ("child", [("work", [])])]
    assert {c.status for c in t.calls.values()} == {"returned"}
    assert {c.process for c in t.all("child")} == {forked.id}
    assert t.run.dropped == 0


def test_processes_forked_before_the_first_call_share_one_run(program):
    program.write("""
        import multiprocessing as mp
        def square(n): return n * n
        if __name__ == "__main__":
            with mp.get_context("fork").Pool(4) as pool:
                print(sum(pool.map(square, range(100), chunksize=1)))
            square(-1)
        """)
    p = program.run()
    assert (p.returncode, p.stdout, p.stderr) == (0, "328350\n", "")
    assert len(program.collectors()) == 1
    t = program.trace()
    assert sorted(c.args["n"] for c in t.all("square")) == list(range(-1, 100))


def test_fork_while_threads_are_traced(program):
    program.write("""
        import os, threading
        stop = False
        def spin(i): return i
        def work():
            i = 0
            while not stop: spin(i); i += 1
        threads = [threading.Thread(target=work) for _ in range(3)]
        for t in threads: t.start()
        def child(): return 1
        for _ in range(30):
            pid = os.fork()
            if not pid: child(); os._exit(0)
            assert os.waitpid(pid, 0)[1] == 0
        stop = True
        for t in threads: t.join()
        """)
    p = program.run()
    assert p.returncode == 0 and "calltape:" not in p.stderr
    t = program.trace()
    assert len(t.all("child")) == 30
    assert t.run.errors is None


def test_many_threads_send_whole_events(program):
    program.write("""
        import threading
        def f(i, text): return text
        def work():
            for i in range(2000): f(i, "x" * 200)
        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads: t.start()
        for t in threads: t.join()
        """)
    assert program.run().returncode == 0
    t = program.trace()
    assert t.run.errors is None
    assert len(t.all("f")) + len(t.all("work")) + t.run.dropped == 16008


def test_program_is_left_alone(program):
    """The collector is not a child, does not hold the output open, and stays off low descriptors."""
    program.write("""
        import os, signal
        signals = []
        def f(): return 1
        before = os.dup(0)
        f()
        assert os.dup(0) == before + 1
        try: os.wait(); print("child")
        except ChildProcessError: print("no child")
        """)
    p = program.run()  # would time out if the collector kept the pipe open
    assert (p.stdout, p.stderr) == ("no child\n", "")


def test_program_that_closes_all_descriptors(program):
    program.write("""
        import os, socket
        def f(x): return x
        f(1)
        os.closerange(3, 2000)
        pairs = [socket.socketpair() for _ in range(20)]
        f(2)
        for a, b in pairs:
            a.close()
            assert b.recv(100) == b""
        print("ok")
        """)
    p = program.run()
    assert (p.returncode, p.stdout) == (0, "ok\n")


def test_ctrl_c_stops_the_program_but_not_the_collector(program):
    program.write("""
        import time
        def wait():
            print("ready", flush=True)
            time.sleep(60)
        wait()
        """)
    p = program.start()
    p.stdout.readline()
    (pid,) = program.collectors()
    os.kill(pid, signal.SIGINT)
    os.kill(pid, signal.SIGHUP)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=10)
    t = program.trace()
    assert t.one("wait").status == "raised"
    assert t.one("wait").output["$type"] == "KeyboardInterrupt"
    assert os.getsid(pid) != os.getsid(0)


def test_secrets_never_reach_the_collector(program):
    program.write("""
        def login(user, password, options): return {"token": password}
        login("jo", "hunter2", {"nested": [{"api-key": "hunter2"}]})
        """)
    assert program.run("--password", "hunter2", "--db-token=hunter2", "-v").returncode == 0
    t = program.trace()
    assert b"hunter2" not in t.raw
    assert t.raw.count(b"[REDACTED]") >= 4


def test_hide_options():
    def hide(*argv):
        return _session.hide_options(argv, lambda name: "password" in name)
    assert hide("app", "--password", "x", "y") == ["app", "--password", "[REDACTED]", "y"]
    assert hide("--password", "--user", "jo") == ["--password", "--user", "jo"]
    assert hide("--password=x=y") == ["--password=[REDACTED]"]


def test_stays_after_the_end_then_exits(program):
    program.write("def f(): return 1\nf()")
    program.run(linger=2)
    assert program.trace().names == ["f"]
    program.wait_for_exit()
    assert not os.path.exists(program.socket)


def test_stop(program):
    program.write("import sys\ndef f():\n print('ready', flush=True); sys.stdin.readline()\nf()")
    p = program.start()
    p.stdout.readline()
    assert request(program.socket, "stop") == b"busy"
    assert program.trace(ended=False).one("f").status == "running"
    p.communicate("\n", timeout=10)
    program.trace()
    assert request(program.socket, "stop") == b"stopped"
    program.wait_for_exit()
    assert not os.path.exists(program.socket)


def test_memory_limit_removes_the_oldest_calls(program):
    program.write("""
        def f(i, text): return i
        def main():
            for i in range(40000): f(i, "x" * 500)
        main()
        """)
    program.run(max_memory="8MB")
    t = program.trace()
    assert len(t.raw) < 8 << 20
    assert t.run.removed > 0
    assert len(t.calls) + t.run.removed + t.run.dropped == 40001
    assert t.one("main").status == "returned"
    numbers = [c.args["i"] for c in t.all("f")]
    assert numbers[-1] == 39999 or t.run.dropped
    assert numbers[0] > 0


def test_bad_input_is_survived(program):
    import socket
    program.write("import sys\ndef f(): return 1\nf(); print('ready', flush=True); sys.stdin.readline(); f()")
    p = program.start()
    p.stdout.readline()
    for junk in (b"nonsense\n", b"[]\n", b"{}\n", b'["unknown"]\n', b'["hello"]\n', b'["hello", {"protocol": 0}]\n', b"3\n", b"no newline"):
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(program.socket)
            s.sendall(junk)
    p.communicate("\n", timeout=30)
    assert program.trace().names == ["f", "f"]


def test_run_folder_must_be_private(monkeypatch, tmp_path):
    monkeypatch.setattr(_transport.os, "getuid", lambda: f"test-{os.getpid()}")
    folder = Path(f"/tmp/calltape-test-{os.getpid()}")
    folder.mkdir(mode=0o755)
    try:
        with pytest.raises(PermissionError):
            _transport.new_run_path()
    finally:
        folder.rmdir()
