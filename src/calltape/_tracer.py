"""Find function calls with sys.monitoring and describe them as events.

Events are tuples passed to `send`, which returns False if it dropped one:

    ("func", id, module, name, file, line)
    ("start", id, parent, thread, task, func, args, via, time)
    ("end", id, status, output, time, active time, yields)

Python does not report events while one of these callbacks is running, so the
callbacks never re-enter themselves, even from a signal handler or __del__.
"""

import os
import sys
import threading
from fnmatch import fnmatchcase
from itertools import count
from time import perf_counter_ns as now

import calltape
from calltape._errors import is_from_program

mon = sys.monitoring
E = mon.events
LOCAL = E.PY_START | E.PY_RETURN | E.PY_YIELD | E.PY_RESUME
# Python 3.12 cannot enable these for a single function, so they are always global.
GLOBAL = E.PY_UNWIND | E.PY_THROW
MAX_VIA = 100
CO_OPTIMIZED, CO_VARARGS, CO_VARKEYWORDS = 0x1, 0x4, 0x8


class Call:
    __slots__ = ("id", "yields", "active", "resumed")

    def __init__(self, id):
        self.id, self.yields, self.active = id, 0, 0


class Tracer:
    def __init__(self, mode, root, capture, send, include=(), exclude=()):
        self.mode = mode
        self.capture = capture
        self.send = send
        self.include, self.exclude = tuple(include), tuple(exclude)
        self.cwd = os.getcwd()
        self.root = os.path.join(os.path.realpath(root), "")
        skip = [os.path.dirname(os.__file__), os.path.dirname(__file__)]
        if sys.prefix != sys.base_prefix:
            skip.append(sys.prefix)
        self.skip = tuple(os.path.join(os.path.realpath(p), "") for p in skip)
        self.tagged = {}  # id(code) -> code
        self.files = {}  # file name -> is it project code?
        self.modules = {}  # module name -> "include", "exclude" or None
        self.reset()

    def reset(self):
        """Forget everything the collector was told. Also used in a forked child."""
        self.calls = {}  # id(frame) -> Call, for calls in progress
        self.funcs = {}  # id(code) -> (function number, code); holding code keeps the id unique
        self.call_ids, self.func_ids = count(1), count(1)
        self.local = threading.local()

    # --- control -------------------------------------------------------------

    def start(self):
        free = [i for i in (3, 4, mon.PROFILER_ID) if mon.get_tool(i) is None]
        if not free:
            raise RuntimeError("no free sys.monitoring tool ID")
        self.tool = free[0]
        mon.use_tool_id(self.tool, "calltape")
        for event, callback in (
            (E.PY_START, self.on_start),
            (E.PY_RETURN, self.on_return),
            (E.PY_UNWIND, self.on_unwind),
            (E.PY_YIELD, self.on_yield),
            (E.PY_RESUME, self.on_resume),
            (E.PY_THROW, self.on_throw),
        ):
            mon.register_callback(self.tool, event, callback)
        calltape._active = self
        mon.set_events(self.tool, GLOBAL | (LOCAL if self.mode == "all" else 0))

    def disable(self):
        calltape._active = None
        mon.set_events(self.tool, 0)
        if self.mode == "tagged":
            for code in self.tagged.values():
                mon.set_local_events(self.tool, code, 0)

    def stop(self):
        self.disable()
        mon.free_tool_id(self.tool)

    def last_call_id(self):
        return next(self.call_ids) - 1

    def tag(self, code):
        self.tagged[id(code)] = code
        if self.mode == "tagged":
            mon.set_local_events(self.tool, code, LOCAL)

    # --- scope ---------------------------------------------------------------

    def is_traced(self, code, frame):
        return id(code) in self.tagged or (self.mode == "all" and self.in_project(code, frame))

    def in_project(self, code, frame):
        name = code.co_name
        if not code.co_flags & CO_OPTIMIZED or name == "__annotate__":
            return False
        if name[0] == "<" and name != "<lambda>":
            return False
        if self.include or self.exclude:
            match = self.match_module(frame.f_globals.get("__name__"))
            if match:
                return match == "include"
        file = code.co_filename
        ok = self.files.get(file)
        if ok is None:
            ok = self.files[file] = self.is_project_file(file)
        return ok

    def match_module(self, module):
        if type(module) is not str:
            return None
        if module not in self.modules:
            def matches(patterns):
                return any(fnmatchcase(module, p) or fnmatchcase(module, p.removesuffix(".*") + ".*")
                           or module == p.removesuffix(".*") for p in patterns)
            self.modules[module] = (
                "exclude" if matches(self.exclude) else "include" if matches(self.include) else None
            )
        return self.modules[module]

    def is_project_file(self, file):
        if file.startswith("<"):
            return False
        path = os.path.realpath(os.path.join(self.cwd, file))
        if not path.startswith(self.root) or path.startswith(self.skip):
            return False
        return not {"site-packages", "dist-packages"} & set(path.split(os.sep))

    # --- describing a call ---------------------------------------------------

    def func_id(self, code, frame):
        """The function's number, or None if announcing it was dropped."""
        known = self.funcs.get(id(code))
        if known:
            return known[0]
        number = next(self.func_ids)
        module = frame.f_globals.get("__name__")
        if not self.send(("func", number, module if type(module) is str else None,
                          code.co_qualname, code.co_filename, code.co_firstlineno)):
            return None
        self.funcs[id(code)] = (number, code)
        return number

    def arguments(self, code, frame):
        n = (code.co_argcount + code.co_kwonlyargcount
             + bool(code.co_flags & CO_VARARGS) + bool(code.co_flags & CO_VARKEYWORDS))
        if not n:
            return {}
        values = frame.f_locals
        argument = self.capture.argument
        return {name: argument(name, values[name]) for name in code.co_varnames[:n]}

    def via(self, frame):
        """Untagged project functions between this call and its nearest traced ancestor."""
        out = []
        frame = frame.f_back
        while frame is not None and id(frame) not in self.calls and len(out) < MAX_VIA:
            if self.in_project(frame.f_code, frame):
                number = self.func_id(frame.f_code, frame)
                if number:
                    out.append(number)
            frame = frame.f_back
        return out[::-1]

    def stack(self):
        try:
            return self.local.stack
        except AttributeError:
            self.local.stack = []
            return self.local.stack

    def suspend(self, call, t):
        call.active += t - call.resumed
        call.resumed = t
        stack = self.stack()
        if stack and stack[-1] is call:
            stack.pop()
        elif call in stack:
            stack.remove(call)

    # --- monitoring callbacks --------------------------------------------------
    # An exception leaving a callback reaches the program, so only the program's own may
    # leave: one raised by a signal handler. It then ends the traced function as well, which
    # on_unwind reports. For this, calls are registered before and removed after sending.

    def on_start(self, code, offset):
        try:
            frame = sys._getframe(1)
            if not self.is_traced(code, frame):
                return mon.DISABLE
            stack = self.stack()
            call = Call(next(self.call_ids))  # used even if dropped, so gaps show what is missing
            func = self.func_id(code, frame)
            if func is None:
                return
            args = self.arguments(code, frame)
            via = self.via(frame) if self.mode == "tagged" else []
            parent = stack[-1].id if stack else None
            self.calls[id(frame)] = call
            stack.append(call)
            call.resumed = now()
            if self.send(("start", call.id, parent, threading.get_ident(), current_task(),
                          func, args, via, now())):
                call.resumed = now()
            else:
                self.calls.pop(id(frame), None)
                stack.remove(call)
        except Exception as e:
            if is_from_program(e):
                raise

    def on_return(self, code, offset, value):
        t = now()
        try:
            frame = sys._getframe(1)
            call = self.calls.get(id(frame))
            if call is None:
                return None if self.is_traced(code, frame) else mon.DISABLE
            self.suspend(call, t)
            self.send(("end", call.id, "returned", self.capture.value(value), t, call.active, call.yields))
            self.calls.pop(id(frame), None)
        except Exception as e:
            if is_from_program(e):
                raise

    def on_unwind(self, code, offset, exc):
        t = now()
        frame = id(sys._getframe(1))
        try:
            self.unwind(frame, exc, t)
        except BaseException as e:
            if is_from_program(e):
                self.unwind(frame, exc, t)  # nothing else will report this call
                raise

    def unwind(self, frame, exc, t):
        call = self.calls.get(frame)
        if call is None:
            return
        self.suspend(call, t)
        # Closing a generator or coroutine early is normal, not an error.
        closed = type(exc) is GeneratorExit and call.yields
        self.send(("end", call.id, "closed" if closed else "raised",
                   None if closed else self.capture.exception(exc), t, call.active, call.yields))
        self.calls.pop(frame, None)

    def on_yield(self, code, offset, value):
        t = now()
        try:
            frame = sys._getframe(1)
            call = self.calls.get(id(frame))
            if call is None:
                return None if self.is_traced(code, frame) else mon.DISABLE
            call.yields += 1
            self.suspend(call, t)
        except Exception as e:
            if is_from_program(e):
                raise

    def on_resume(self, code, offset):
        try:
            frame = sys._getframe(1)
            call = self.calls.get(id(frame))
            if call is None:
                return None if self.is_traced(code, frame) else mon.DISABLE
            self.stack().append(call)
            call.resumed = now()
        except Exception as e:
            if is_from_program(e):
                raise

    def on_throw(self, code, offset, exc):
        try:
            call = self.calls.get(id(sys._getframe(1)))
            if call is not None:
                self.stack().append(call)
                call.resumed = now()
        except Exception as e:
            if is_from_program(e):
                raise


def current_task():
    """The running asyncio task's name, or None. Never imports asyncio itself."""
    aio = sys.modules.get("_asyncio")
    if aio is None or aio._get_running_loop() is None:
        return None
    task = aio.current_task()
    if type(task) is not aio.Task:
        return None
    name = task.get_name()
    return name if type(name) is str else None
