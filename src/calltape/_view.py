"""Find runs and present them: call tree, slowest functions, errors and JSON export."""

import json
import os
import sqlite3
import time
from collections import deque
from urllib.parse import quote

from calltape import _config, _transport
from calltape._capture import REDACTED
from calltape._store import SHIFT

MAX_TEXT = 80
MAX_STACK = 30


class NotFound(Exception):
    pass


class Run:
    """One run in an open database."""

    def __init__(self, db, id, note=None):
        db.row_factory = sqlite3.Row
        self.db = db
        self.row = db.execute("select * from runs where id = ?", (id,)).fetchone()
        self.processes = db.execute("select * from processes where run = ? order by id", (id,)).fetchall()
        self.functions = {}
        for p in self.processes:
            for f in db.execute("select * from functions where id >= ? and id < ?", id_range(p["id"])):
                self.functions[f["id"]] = f
        self.note = note

    @property
    def status(self):
        return self.processes[0]["status"] if self.row["ended"] else "running"

    def calls(self, columns="*", where="1"):
        """The run's calls. Each one comes after its parent."""
        for p in self.processes:
            yield from self.db.execute(
                f"select {columns} from calls where id >= ? and id < ? and ({where}) order by id", id_range(p["id"]))

    def count(self, where="1"):
        return sum(n for (n,) in self.calls("count(*)", where))

    def call(self, id):
        return self.db.execute("select * from calls where id = ?", (id,)).fetchone()


def id_range(process):
    return process << SHIFT, (process + 1) << SHIFT


# --- finding runs --------------------------------------------------------------


def sockets():
    """{run ID: socket path}, newest first."""
    try:
        names = os.listdir(_transport.folder())
    except FileNotFoundError:
        names = []
    ids = sorted((n.removesuffix(".sock") for n in names if n.endswith(".sock")), reverse=True)
    return {id: f"{_transport.folder()}/{id}.sock" for id in ids}


def ask(path, command):
    """Like request(), but None if the collector is gone."""
    try:
        return _transport.request(path, command)
    except (ConnectionError, FileNotFoundError):
        return None


def active():
    """{run ID: summary} for all running collectors, newest first."""
    found = {id: ask(path, "info") for id, path in sockets().items()}
    return {id: json.loads(info) for id, info in found.items() if info}


def pick(ids, wanted):
    """The newest run, or the one whose ID starts with `wanted`. `ids` is newest first."""
    if wanted:
        ids = [id for id in ids if id == wanted] or [id for id in ids if id.startswith(wanted)]
        if len(ids) > 1:
            raise NotFound(f"{wanted} matches several runs: {', '.join(ids)}")
    if not ids:
        raise NotFound(f"there is no run {wanted}" if wanted else "there are no runs")
    return ids[0]


def open_file(path):
    if not os.path.exists(path):
        raise NotFound(f"{path} does not exist")
    _config.check_database(path)
    db = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro", uri=True, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def file_runs(path):
    """Open a file and bring its unfinished runs up to date. Returns (db, {run ID: note}), newest first."""
    db = open_file(path)
    notes, paths = {}, sockets()
    for id, ended in db.execute("select id, ended from runs order by started desc, id desc").fetchall():
        notes[id] = None
        if not ended:
            reply = ask(paths[id], "sync") if id in paths else None
            if reply is None:
                notes[id] = "the collector stopped before the run ended"
            elif reply == b"memory":
                notes[id] = f"the file could not be written; the rest is in memory: calltape show {id}"
    return db, notes


def open_run(path, wanted):
    if path:
        db, notes = file_runs(path)
        id = pick(list(notes), wanted)
        return Run(db, id, notes[id])
    running = active()
    try:
        id = pick(list(running), wanted)
    except NotFound as e:
        raise NotFound(f"{e} in memory. For a run saved in a file, add --db FILE") from None
    if running[id]["db"]:
        return open_run(running[id]["db"], id)
    db = sqlite3.connect(":memory:")
    db.deserialize(_transport.request(sockets()[id], "snapshot"))
    return Run(db, id)


# --- text ------------------------------------------------------------------------


def line(text):
    """Keep control characters in recorded names away from the terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def duration(ns):
    if ns is None:
        return "-"
    for limit, unit, size in ((1e3, "ns", 1), (1e6, "µs", 1e3), (1e9, "ms", 1e6)):
        if ns < limit:
            return f"{ns / size:.3g} {unit}" if ns / size < 100 else f"{ns / size:.0f} {unit}"
    return f"{ns / 1e9:.2f} s"


def plural(n, word, many=None):
    return f"{n:,} {word if n == 1 else many or word + 's'}"


def render(v):
    """Show a captured value much like Python would."""
    if type(v) is str:
        return v if v == REDACTED else repr(v)
    if type(v) is list:
        return f"[{', '.join(map(render, v))}]"
    if type(v) is not dict:
        return repr(v)
    if "$error" in v:
        return f"<not captured: {v['$error']}>"
    if "$type" not in v:
        return "{" + ", ".join(f"{k!r}: {render(x)}" for k, x in v.items()) + "}"
    kind, value, more = v["$type"], v.get("$value"), "..." if v.get("$truncated") else ""
    short = kind.rpartition(".")[2]
    if "$name" in v:
        return f"<{short} {v['$name']}>"
    if "$args" in v:
        return f"{short}({', '.join(map(render, v['$args']))})"
    if kind in ("list", "tuple", "set", "frozenset") and value is not None:
        items = ", ".join([*map(render, value), *([more] if more else [])])
        if kind == "list":
            return f"[{items}]"
        if kind == "tuple":
            return f"({items},)" if len(value) == 1 and not more else f"({items})"
        braces = f"{{{items}}}" if items else ""
        return braces if kind == "set" and items else f"{kind}({braces})"
    if kind == "dict" and value is not None:
        pairs = value.items() if type(value) is dict else value
        body = [f"{render(k)}: {render(x)}" for k, x in pairs]
        return "{" + ", ".join([*body, *([more] if more else [])]) + "}"
    if kind in ("int", "float", "bytes", "bytearray") and value is not None:
        return value + more
    if kind == "str" and value is not None:
        return repr(value) + more
    attrs = v.get("$attrs", {})
    parts = [render(value)] if value is not None else []
    parts += [f"{k}={render(x)}" for k, x in (attrs.items() if type(attrs) is dict else attrs)]
    if parts or more:
        return f"{short}({', '.join([*parts, *([more] if more else [])])})"
    return f"<{kind}>"


def cut(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 3] + "..."


def command(text):
    return " ".join(["python", *json.loads(text)[1:]])


def function_name(run, id):
    f = run.functions.get(id)
    return f"{f['module']}.{f['name']}" if f else "?"


def describe(run, call):
    args = ", ".join(f"{k}={cut(render(v))}" for k, v in json.loads(call["args"]).items())
    return f"{function_name(run, call['function'])}({args})"


def outcome(call):
    if call["status"] == "returned":
        return f" -> {cut(render(json.loads(call['output'])))}"
    if call["status"] == "raised":
        return f" raised {cut(render(json.loads(call['output'])))}"
    return f" {call['status'].upper()}"


def header(run):
    row = run.row
    calls = run.count()
    took = duration(row["ended"] - row["started"]) if row["ended"] else "still running"
    yield line(f"Run {row['id']}: {run.status}, {plural(calls, 'call')}, "
               f"{plural(len(run.processes), 'process', 'processes')}, {took}")
    yield line(f"Command: {command(row['command'])}")
    if row["dropped"]:
        yield f"Warning: {plural(row['dropped'], 'call')} dropped because the program outran the collector"
    if row["removed"]:
        yield f"Warning: {plural(row['removed'], 'early call')} removed to stay within the memory limit"
    if row["errors"]:
        yield line(f"Warning: {row['errors']}")
    if run.note:
        yield line(f"Warning: {run.note}")
    interrupted = run.count("status = 'interrupted'")
    if interrupted:
        yield f"Warning: {plural(interrupted, 'call')} interrupted; see --errors"
    if run.status in ("crashed", "exited"):
        yield "Warning: the program ended abruptly, so its latest calls may be missing"
    yield ""


# --- views -------------------------------------------------------------------------


def summary(db, id):
    run = Run(db, id)
    return {"started": run.row["started"], "status": run.status, "calls": run.count(),
            "command": command(run.row["command"])}


def runs(path):
    if path:
        db, notes = file_runs(path)
        found = {id: summary(db, id) for id in notes}
        for id, note in notes.items():
            if note:
                found[id]["status"] = "incomplete"
    else:
        found = active()
    if not found:
        raise NotFound(f"there are no runs in {path}" if path
                       else "there are no runs in memory. For runs saved in a file, add --db FILE")
    width = max(map(len, found))
    yield f"{'RUN':{width}}  {'STARTED':19}  {'STATUS':10}  {'CALLS':>10}  COMMAND"
    for id, s in found.items():
        started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s["started"] / 1e9))
        yield line(f"{id:{width}}  {started}  {s['status']:10}  {s['calls']:>10,}  {s['command']}")


def tree(run, limit):
    """The first `limit` calls. Parents come before children, so no shown call lacks a shown parent."""
    yield from header(run)
    shown = []
    for call in run.calls():
        if len(shown) == limit:
            break
        shown.append(call)
    ids = {c["id"] for c in shown}
    children = {}
    for c in shown:
        children.setdefault(c["parent"] if c["parent"] in ids else None, []).append(c)
    threads = {}
    for c in shown:
        threads.setdefault(c["process"], []).append(c["thread"])
    pids = {p["id"]: p["pid"] for p in run.processes}
    process = None
    todo = [(c, 0) for c in reversed(children.get(None, []))]
    while todo:
        call, depth = todo.pop()
        if call["process"] != process:
            process = call["process"]
            if len(run.processes) > 1:
                yield f"process {pids[process]}"
        where = []
        if not depth:
            if call["parent"]:
                where.append("caller not recorded")
            if call["task"]:
                where.append(f"task {call['task']}")
            if call["thread"] != threads[process][0]:
                where.append(f"thread {call['thread']}")
        if call["via"]:
            where.append("via " + " > ".join(function_name(run, f) for f in json.loads(call["via"])))
        took = f"  {duration(call['end'] - call['start'])}" if call["end"] else ""
        yield line("  " * depth + describe(run, call) + outcome(call) + took
                   + (f"  [{', '.join(where)}]" if where else ""))
        todo += [(c, depth + 1) for c in reversed(children.get(call["id"], []))]
    hidden = run.count() - len(shown)
    if hidden:
        yield f"... {plural(hidden, 'more call')} not shown; use --limit N to see more"


def slowest(run, limit):
    """Functions by total time. A recursive function's time counts once, at its outermost call."""
    yield from header(run)
    stats = {}  # function name -> [calls, total, self]
    inside, sets = {}, {}  # call -> functions it runs inside of, sharing equal sets
    owner = {}
    empty = frozenset()
    for id, parent, function, start, end, active in run.calls("id, parent, function, start, end, active"):
        name = function_name(run, function)
        owner[id] = name
        outer = inside.get(parent, empty)
        key = outer, name
        if key not in sets:
            sets[key] = outer | {name}
        inside[id] = sets[key]
        s = stats.setdefault(name, [0, 0, 0])
        s[0] += 1
        if end is not None:
            if name not in outer:
                s[1] += end - start
            s[2] += active
            if parent in owner:
                stats[owner[parent]][2] -= active
    # The active time of a call that never ended is unknown, so do not show it as negative.
    yield f"{'CALLS':>10}  {'TOTAL':>8}  {'SELF':>8}  FUNCTION"
    for name, (calls, total, own) in sorted(stats.items(), key=lambda x: -x[1][1])[:limit]:
        yield line(f"{calls:>10,}  {duration(total):>8}  {duration(max(own, 0)):>8}  {name}")


def errors(run, limit):
    """Where each error began, and the calls that led there."""
    yield from header(run)
    bad = {c["id"]: c for c in run.calls(where="status in ('raised', 'interrupted')")}

    def what(call):
        if call["status"] == "interrupted":
            return "interrupted"
        output = json.loads(call["output"])
        return json.dumps([output.get("$type"), output.get("$args")])
    # An error passing through several calls is one error; show the innermost.
    passed_on = {c["parent"] for c in bad.values() if c["parent"] in bad and what(c) == what(bad[c["parent"]])}
    found = [c for c in bad.values() if c["id"] not in passed_on]
    if not found:
        yield "No errors."
    for call in found[:limit]:
        if call["status"] == "interrupted":
            yield line(f"INTERRUPTED in {describe(run, call)}")
        else:
            output = json.loads(call["output"])
            yield line(f"{cut(render(output))} in {describe(run, call)}")
            if output.get("$traceback"):
                file, number, _ = output["$traceback"][-1]
                yield line(f"  raised at {file}:{number}")
        stack = deque()
        while call is not None:
            stack.appendleft(call)
            call = call["parent"] and run.call(call["parent"])
        stack = list(stack)
        skipped = len(stack) - MAX_STACK
        if skipped > 0:
            stack[MAX_STACK // 2:-MAX_STACK // 2] = [None]
        for c in stack:
            if c is None:
                yield f"    ... {plural(skipped, 'call')} ..."
                continue
            for f in json.loads(c["via"] or "[]"):
                yield line(f"    {function_name(run, f)}  (not tagged)")
            f = run.functions.get(c["function"])
            yield line(f"    {describe(run, c)}" + (f"  {f['file']}:{f['line']}" if f else ""))
        yield ""
    if len(found) > limit:
        yield f"... {plural(len(found) - limit, 'more error')} not shown; use --limit N to see more"


def export(run, f):
    """Write the whole run as JSON, one call at a time."""
    run.db.execute("begin")  # one consistent view, even if the run is in progress
    json_columns = {"command", "args", "via", "output"}

    def record(row):
        return json.dumps({k: json.loads(row[k]) if k in json_columns and row[k] else row[k] for k in row.keys()})

    def array(rows):
        for i, row in enumerate(rows):
            f.write((",\n" if i else "\n") + record(row))
    f.write('{"format": "calltape", "version": 1,\n"run": ' + record(run.row))
    for name, rows in (("processes", run.processes), ("functions", run.functions.values()), ("calls", run.calls())):
        f.write(f',\n"{name}": [')
        array(rows)
        f.write("]")
    f.write("}\n")
    run.db.execute("commit")


def stop():
    """Stop collectors whose program has ended. Returns (stopped, still in use)."""
    replies = [ask(path, "stop") for path in sockets().values()]
    return replies.count(b"stopped"), replies.count(b"busy")
