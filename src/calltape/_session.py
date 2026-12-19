"""Start tracing in this process."""

import atexit
import os
import sys
import time

from calltape._capture import REDACTED, Capture
from calltape._tracer import Tracer
from calltape._transport import PROTOCOL, Transport, new_run_path


def start(mode, root, db, include, exclude, redact, max_value, max_memory, linger):
    capture = Capture(max_value, redact)
    # Child processes find the run through the environment. The run is named now, but its
    # collector starts with the first traced call in any of the processes.
    path = os.environ.get("CALLTAPE_RUN") or new_run_path()
    os.environ["CALLTAPE_RUN"] = path
    os.environ["CALLTAPE_ROOT"] = root  # children may start in another directory
    if db:
        os.environ["CALLTAPE_DB"] = db

    def hello():
        return {
            "protocol": PROTOCOL, "pid": os.getpid(), "parent_pid": os.getppid(),
            "command": hide_options(sys.orig_argv, capture.is_sensitive), "directory": os.getcwd(),
            "mode": mode, "python": sys.version.split()[0],
            "time": time.time_ns(), "clock": time.perf_counter_ns(),
        }

    transport = Transport(path, hello, lambda: tracer.disable(), {"max_memory": max_memory, "linger": linger, "db": db})
    tracer = Tracer(mode, root, capture, transport.send, include, exclude)

    def after_fork_in_child():
        transport.after_fork_in_child()
        tracer.reset()

    def finish():
        tracer.stop()
        transport.close(tracer.last_call_id())

    tracer.start()
    if hasattr(os, "register_at_fork"):  # not on Windows, which has no fork
        os.register_at_fork(before=transport.before_fork, after_in_parent=transport.after_fork_in_parent,
                            after_in_child=after_fork_in_child)
    atexit.register(finish)


def hide_options(argv, is_sensitive):
    """Redact the values of options such as --password."""
    out, hide = [], False
    for arg in argv:
        name, equals, _ = arg.partition("=")
        if hide and not arg.startswith("-"):
            arg = REDACTED
        hide = False
        if arg.startswith("-") and is_sensitive(name[:100]):
            if equals:
                arg = f"{name}={REDACTED}"
            else:
                hide = True
        out.append(arg[:500])
    return out
