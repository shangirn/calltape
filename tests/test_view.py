import json
import re
import subprocess

import pytest
from conftest import CALLTAPE, WINDOWS, posix_only

from calltape import _view
from calltape._capture import Capture

SHOP = """
    import sys
    class Order:
        def __init__(self, id): self.id = id; self.token = "hunter2"
    def price(order, *extra): return (1.5, None)
    def check(n):
        if n < 0: raise ValueError("bad", n)
        return check(n - 1) if n else "ok"
    def wrap(n): return check(n)
    def main():
        price(Order(7), "a\\x1b[31m", {1})
        check(2)
        try: wrap(-1)
        except ValueError: pass
    main()
    """


@pytest.fixture
def shop(program):
    program.write(SHOP)
    program.run()
    program.trace()
    return program


def test_show(shop):
    out = shop.calltape("show")
    lines = out.splitlines()
    assert re.match(r"Run run: finished, 8 calls, 1 process, \d", lines[0])
    assert re.fullmatch(r"Command: python .*[/\\]app.py", lines[1])
    body = [re.sub(r"  [\d.]+ (ns|µs|ms|s)$", "  TIME", x) for x in lines[3:]]
    assert body == [
        "__main__.main() -> None  TIME",
        "  __main__.Order.__init__(self=<__main__.Order>, id=7) -> None  TIME",
        "  __main__.price(order=Order(id=7, token=[REDACTED]), extra=('a\\x1b[31m', {1})) -> (1.5, None)  TIME",
        "  __main__.check(n=2) -> 'ok'  TIME",
        "    __main__.check(n=1) -> 'ok'  TIME",
        "      __main__.check(n=0) -> 'ok'  TIME",
        "  __main__.wrap(n=-1) raised ValueError('bad', -1)  TIME",
        "    __main__.check(n=-1) raised ValueError('bad', -1)  TIME",
    ]


def test_limit(shop):
    out = shop.calltape("show", "--limit", "2")
    assert "... 6 more calls not shown" in out and "price" not in out


def test_errors_show_where_they_began(shop):
    out = shop.calltape("show", "--errors")
    assert out.count("ValueError('bad', -1) in ") == 1
    assert "ValueError('bad', -1) in __main__.check(n=-1)\n  raised at " in out
    assert re.search(r"raised at .*app.py:7\n    __main__.main\(\)  .*\n    __main__.wrap\(n=-1\)  .*\n    __main__.check", out)


def test_errors_after_a_crash(program):
    program.write("import os\ndef a(): b(1)\ndef b(x): os.kill(os.getpid(), 9)\na()")
    program.run()
    program.trace()
    out = program.calltape("show", "--errors")
    assert "Run run: crashed" in out and "2 calls interrupted" in out and "latest calls may be missing" in out
    assert "INTERRUPTED in __main__.b(x=1)\n    __main__.a()" in out
    assert out.count("INTERRUPTED in") == 1


def test_slowest_counts_recursion_once(program):
    program.write("""
        import time
        def down(n):
            time.sleep(0.02)
            if n: down(n - 1)
        def quick(): pass
        def main():
            down(4); quick()
            time.sleep(0.03)
        main()
        """)
    program.run()
    program.trace()
    out = program.calltape("show", "--slowest", "2")
    ms = {"µs": 0.001, "ms": 1, "s": 1000}
    rows = [(calls, float(total) * ms[a], float(own) * ms[b], name) for calls, total, a, own, b, name in
            (line.split() for line in out.split("FUNCTION\n")[1].splitlines())]
    (main_calls, main_total, main_self, main), (calls, total, own, down) = rows
    assert (main, main_calls, down, calls) == ("__main__.main", "1", "__main__.down", "5")
    # Adding up the nested calls would make down() look about three times slower than main().
    assert 100 <= own <= total * 1.01
    assert main_self >= 30 and total + 30 <= main_total * 1.01


def test_tagged_stack_and_tasks(program):
    program.write("""
        import asyncio, calltape
        @calltape.tag
        async def job(): return middle()
        def middle(): return low()
        @calltape.tag
        def low(): raise KeyError("x")
        async def main(): await asyncio.gather(asyncio.create_task(job(), name="A"), return_exceptions=True)
        asyncio.run(main())
        """)
    program.run(mode="tagged")
    program.trace()
    assert re.search(r"__main__.job\(\) raised .* \[task A\]\n  __main__.low\(\) raised .*\[via __main__.middle\]",
                     program.calltape("show"))
    assert re.search(r"job\(\) .*\n    __main__.middle  \(not tagged\)\n    __main__.low\(\)",
                     program.calltape("show", "--errors"))


@posix_only
def test_several_processes(program):
    program.write("import os\ndef f(x): return x\nf(1)\npid = os.fork()\nf(2)\nif pid: os.wait()\nelse: os._exit(0)")
    program.run()
    t = program.trace()
    out = program.calltape("show")
    assert "3 calls, 2 processes" in out
    assert [line for line in out.splitlines() if line.startswith("process ")] == [
        f"process {p.pid}" for p in t.processes]


def test_export(shop, tmp_path):
    out = tmp_path / "run.json"
    assert shop.calltape("export", "--output", out) == ""
    data = json.loads(out.read_text())
    assert list(data) == ["format", "version", "run", "processes", "functions", "calls"]
    assert (data["format"], data["version"], data["run"]["id"]) == ("calltape", 1, "run")
    assert len(data["calls"]) == 8
    names = {f["id"]: f["name"] for f in data["functions"]}
    price = next(c for c in data["calls"] if names[c["function"]] == "price")
    assert price["args"]["order"] == {"$type": "__main__.Order", "$attrs": {"id": 7, "token": "[REDACTED]"}}
    assert price["output"] == {"$type": "tuple", "$value": [1.5, None]}
    assert "hunter2" not in out.read_text()
    if not WINDOWS:  # there, a file gets the permissions of its folder
        assert out.stat().st_mode & 0o077 == 0
    assert json.loads(shop.calltape("export", "--output", "-")) == data


def test_export_does_not_overwrite_its_own_database(program, tmp_path):
    program.write("def f(): pass\nf()")
    db = tmp_path / "t.db"
    program.run(db=db)
    program.wait_for_exit()
    before = db.read_bytes()
    assert "is the database itself" in program.calltape("export", "--db", db, "--output", db)
    assert db.read_bytes() == before


def test_runs_and_stop(shop):
    lines = shop.calltape("runs").splitlines()
    assert lines[0].split() == ["RUN", "STARTED", "STATUS", "CALLS", "COMMAND"]
    assert lines[1].split()[0] == "run" and " finished " in lines[1] and " 8 " in lines[1]
    assert shop.calltape("stop") == "Stopped 1.\n"
    shop.wait_for_exit()
    assert "there are no runs in memory" in shop.calltape("runs")
    assert "add --db FILE" in shop.calltape("show")
    assert shop.calltape("stop") == "Stopped 0.\n"


def test_unknown_run(shop):
    assert "there is no run nope" in shop.calltape("show", "nope")
    assert "does not exist" in shop.calltape("show", "--db", "/nowhere/x.db")


def test_output_can_be_cut_short(program):
    program.write("def f(x): pass\nfor i in range(20000): f(i)")
    program.run()
    program.trace()
    p = subprocess.Popen([CALLTAPE, "show", "--limit", "20000"], env=program.env(),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    first = p.stdout.readline()
    p.stdout.close()  # like `| head -1`
    assert first.startswith("Run run") and p.stderr.read() == ""
    p.wait(timeout=30)


def test_plain_terminal(shop):
    env = {**shop.env(), "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"}
    p = subprocess.run([CALLTAPE, "show"], env=env, capture_output=True, text=True)
    assert p.returncode == 0 and p.stderr == "" and p.stdout.isascii()


class Thing:
    def __init__(self):
        self.a = [1]


@pytest.mark.parametrize("value, text", [
    ((1,), "(1,)"), ((), "()"), (set(), "set()"), ({1}, "{1}"), (frozenset([1]), "frozenset({1})"), ([None, True], "[None, True]"),
    ({"a": (1, 2)}, "{'a': (1, 2)}"), ({1: 2}, "{1: 2}"), (b"x", "b'x'"), (2**70, str(2**70)),
    (float("nan"), "nan"), ("x" * 3000, repr("x" * 2048) + "..."), (Thing(), "Thing(a=[1])"),
    (int, "<type int>"), (object(), "<object>"), pytest.param(10**5000, "int(...)", id="huge-int"), (ValueError("a"), "ValueError('a')"),
])
def test_render(value, text):
    assert _view.render(json.loads(json.dumps(Capture().value(value)))) == text


def test_durations():
    assert [_view.duration(n) for n in (5, 1234, 56_700_000, 999_900_000, 1_234_000_000)] == [
        "5 ns", "1.23 µs", "56.7 ms", "1000 ms", "1.23 s"]
