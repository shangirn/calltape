import pytest
from conftest import posix_only


def test_all_mode_records_project_functions_only(trace):
    t = trace("""
        import json, helper
        from site_like import x
        class A:
            y = [i for i in range(3)]
            def method(self, a: int): return helper.double(a)
            @staticmethod
            def static(): return (lambda: 5)()
        A().method(2)
        A.static()
        A.method.__annotations__
        json.dumps({"a": 1}, indent=2)
        list(i for i in range(3))
        x()
        """, files={"helper.py": "def double(n): return n * 2",
                    "site_like.py": "import os, sys; sys.path.append(os.path.join(os.path.dirname(__file__), 'env', 'site-packages'))\n"
                                    "from installed import x",
                    "env/site-packages/installed.py": "def x(): pass"})
    assert t.tree() == [("A.method", [("double", [])]), ("A.static", [("A.static.<locals>.<lambda>", [])])]


def test_include_and_exclude(trace):
    files = {"noisy/__init__.py": "def a(): pass", "noisy/sub.py": "def b(): pass"}
    source = """
        import textwrap, noisy, noisy.sub
        noisy.a(); noisy.sub.b(); textwrap.dedent(" x")
        """
    assert trace(source, files=files).names == ["a", "b"]
    assert trace(source, files=files, exclude=["noisy.*"]).names == []
    assert trace(source, files=files, exclude=["noisy.sub"]).names == ["a"]
    assert "dedent" in trace(source, files=files, include=["textwrap"]).names
    assert "dedent" not in trace(source, files=files, include=["textwrap"], exclude=["textwrap"]).names


def test_including_modules_the_tracer_uses_is_safe(trace):
    t = trace("import json\ndef f(): return json.dumps(1)\nf()", include=["json", "fnmatch", "threading"])
    assert t.one("dumps").parent == t.one("f").id


def test_arguments_and_output(trace):
    t = trace("""
        def f(a, /, b, *rest, c=3, password="pw", **kw):
            return (lambda: a)() + b
        f(1, 2, 4, d=5)
        """)
    call = t.one("f")
    assert call.args == {"a": 1, "b": 2, "c": 3, "password": "[REDACTED]",
                         "rest": {"$type": "tuple", "$value": [4]}, "kw": {"d": 5}}
    assert (call.status, call.output) == ("returned", 3)


def test_arguments_keep_their_entry_value(trace):
    t = trace("""
        def f(items, n):
            items.append(3); n = 9
            return items
        f([1], 1)
        """)
    assert t.one("f").args == {"items": [1], "n": 1}
    assert t.one("f").output == [1, 3]


def test_exceptions(trace):
    t = trace("""
        def inner(): raise ValueError("bad")
        def outer(): inner()
        def catches():
            try: outer()
            except ValueError: return "ok"
        catches()
        """)
    assert t.one("catches").output == "ok"
    for name in ("inner", "outer"):
        call = t.one(name)
        assert call.status == "raised"
        assert (call.output["$type"], call.output["$args"]) == ("ValueError", ["bad"])
    assert [(line, fn) for _, line, fn in t.one("outer").output["$traceback"]] == [(3, "outer"), (2, "inner")]


def test_generators(trace):
    t = trace("""
        def step(i): return i
        def gen(n):
            for i in range(n): yield step(i)
        def consumer(): return sum(gen(3))
        consumer()
        g = gen(5); next(g); step("outside"); g.close()
        """)
    assert t.tree() == [("consumer", [("gen", [("step", [])] * 3)]), ("gen", [("step", [])]), ("step", [])]
    full, closed = t.all("gen")
    assert (full.status, full.yields) == ("returned", 3)
    assert (closed.status, closed.yields) == ("closed", 1)


def test_async_tasks_do_not_mix(trace):
    t = trace("""
        import asyncio
        def note(x): return x
        async def leaf(name):
            await asyncio.sleep(0.02)
            return note(name)
        async def job(name):
            await leaf(name); await leaf(name)
        async def main():
            async with asyncio.TaskGroup() as g:
                g.create_task(job("a"), name="A"); g.create_task(job("b"), name="B")
        asyncio.run(main())
        """)
    job = ("job", [("leaf", [("note", [])])] * 2)
    assert t.tree() == [("main", []), job, job]
    for c in t.calls.values():
        if c.name != "main":
            assert c.task == {"a": "A", "b": "B"}[c.args.get("name") or c.args.get("x")]
    assert t.one("main").status == "returned"
    leaf = t.all("leaf")[0]
    assert leaf.duration - leaf.active >= 15e6  # waiting is not active time


def test_cancelled_task_and_async_generator(trace):
    t = trace("""
        import asyncio
        async def agen():
            yield 1
            yield 2
        async def forever(): await asyncio.sleep(60)
        async def main():
            task = asyncio.create_task(forever())
            await asyncio.sleep(0)
            task.cancel()
            return [x async for x in agen()]
        asyncio.run(main())
        """)
    assert t.one("forever").status == "raised"
    assert t.one("forever").output["$type"].endswith("CancelledError")
    assert t.one("agen").status == "returned"
    assert t.one("agen").parent == t.one("main").id
    assert t.one("main").output == [1, 2]


def test_threads(trace):
    t = trace("""
        import threading, time
        def inner(): time.sleep(0.01)
        def work():
            for _ in range(3): inner()
        ts = [threading.Thread(target=work) for _ in range(4)]
        [x.start() for x in ts]; [x.join() for x in ts]
        """)
    assert t.tree() == [("work", [("inner", [])] * 3)] * 4
    for c in t.all("inner"):
        assert c.thread == t.calls[c.parent].thread


def test_timing(trace):
    t = trace("""
        import time
        def child(): time.sleep(0.05)
        def parent(): time.sleep(0.02); child()
        start = time.perf_counter_ns()
        parent()
        print(time.perf_counter_ns() - start)
        """)
    parent, child = t.one("parent"), t.one("child")
    # Sleeps can take much longer than asked on a busy machine, so compare with the program's own clock.
    total = int(t.stdout)
    assert 50e6 <= child.active <= child.duration < parent.duration <= total
    assert 20e6 <= parent.active - child.active <= total - 50e6


def test_deep_recursion_still_ends_the_same_way(trace):
    t = trace("""
        def f(n): return f(n + 1)
        try: f(0)
        except RecursionError: print("caught")
        def g(n): return n and g(n - 1)
        print(g(500))
        """)
    assert t.stdout == "caught\n0\n"
    assert len(t.all("g")) == 501


@posix_only
def test_signal_handlers_and_finalisers(trace):
    t = trace("""
        import os, signal
        class D:
            def __del__(self): helper()
        def helper(): pass
        signal.signal(signal.SIGALRM, lambda *a: helper())
        signal.setitimer(signal.ITIMER_REAL, 0.0005, 0.0005)
        def f(d): return 1
        for _ in range(20000): f(D())
        signal.setitimer(signal.ITIMER_REAL, 0)
        """)
    assert len(t.all("f")) == 20000
    assert all(c.status == "returned" for c in t.calls.values())
    assert all(c.parent is None for c in t.all("f"))


def test_tagged_mode(trace):
    t = trace("""
        import functools, contextlib, calltape
        def logged(fn):
            @functools.wraps(fn)
            def wrapper(*a): return fn(*a)
            return wrapper
        @calltape.tag
        def top(): return middle()
        def middle(): return deeper()
        def deeper(): return [low(), C().m(), C.c(), C.s(), both()]
        @calltape.tag
        def low(): return 1
        class C:
            @calltape.tag
            def m(self): return 2
            @calltape.tag
            @classmethod
            def c(cls): return 3
            @staticmethod
            @calltape.tag
            def s(): return 4
        @calltape.tag
        @logged
        def both(): return other()
        @logged
        def other(): return 5
        @calltape.tag
        @contextlib.contextmanager
        def ctx(): yield
        print(top())
        with ctx(): pass
        """, mode="tagged")
    assert t.stdout == "[1, 2, 3, 4, 5]\n"
    assert t.tree() == [("top", [("low", []), ("C.m", []), ("C.c", []), ("C.s", []), ("both", [])]), ("ctx", [])]
    assert t.one("top").via == []
    assert t.one("low").via == ["middle", "deeper"]
    assert t.one("both").via == ["middle", "deeper", "logged.<locals>.wrapper"]


def test_tag_returns_the_same_object_and_rejects_non_functions():
    import calltape._tracer  # loaded but not running

    def f(): pass
    assert calltape.tag(f) is f
    for bad in (int, len, 3):
        with pytest.raises(TypeError, match="expects a function"):
            calltape.tag(bad)


def test_dropped_start_leaves_a_consistent_tree():
    import os

    from calltape._capture import Capture
    from calltape._tracer import Tracer

    events = []

    def send(event):
        if event[0] == "start" and event[6] == {"drop": True}:
            return False
        events.append(event)
        return True

    def child(): pass
    def middle(drop): child()
    def outer(): middle(True)

    tracer = Tracer("all", os.path.dirname(__file__), Capture(), send)
    tracer.start()
    try:
        outer()
    finally:
        tracer.stop()
    starts = [e for e in events if e[0] == "start"]
    ends = [e for e in events if e[0] == "end"]
    assert len(starts) == len(ends) == 2
    assert starts[1][2] == starts[0][1]
    assert not tracer.calls
