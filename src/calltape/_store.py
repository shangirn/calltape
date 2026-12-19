"""The run database: schema and writes."""

import json
import os
import sqlite3
import time

from calltape._config import APPLICATION_ID, SCHEMA_VERSION

SCHEMA = f"""
create table runs (
    id text primary key, started integer, ended integer, command text, directory text, mode text,
    python text, dropped integer not null default 0, removed integer not null default 0, errors text);
create table processes (
    id integer primary key, run text, pid integer, parent_pid integer, command text,
    started integer, ended integer, status text, dropped integer not null default 0);
create table functions (
    id integer primary key, process integer, module text, name text, file text, line integer);
create table calls (
    id integer primary key, process integer, parent integer, thread integer, task text,
    function integer, args text, via text, start integer, status text,
    output text, end integer, active integer, yields integer);
pragma application_id = {APPLICATION_ID};
pragma user_version = {SCHEMA_VERSION};
"""
# Call and function IDs are unique in the file: the process ID is in the upper bits.
# Within a process they count up, so a parent always has a lower ID than its children.
SHIFT = 40
LOCK_TIMEOUT = 10


class Process:
    """What the collector remembers about a connected process."""

    def __init__(self, id, clock_offset):
        self.id = id
        self.base = id << SHIFT
        self.offset = clock_offset
        self.received = self.last_id = 0
        self.open = set()


class Store:
    """Writes one run to a file, or to memory if there is no file or it stops working."""

    def __init__(self, run_id, max_bytes, path=None):
        self.run_id = run_id
        self.max_bytes = max_bytes
        self.path = path
        self.functions, self.new, self.ended = [], {}, []
        self.bad_lines = 0
        self.problem = None  # why the file is not used any more
        try:
            self.db = open_file(path) if path else open_memory()
        except (sqlite3.Error, OSError) as e:
            self.path, self.db = None, open_memory()
            self.problem = f"could not write to {path} ({e})"

    def write(self, action):
        """Run `action` in a transaction. If the file fails, do it in memory instead."""
        try:
            return self.transaction(action)
        except sqlite3.Error as e:
            if self.path is None:
                raise
            self.leave_file(e)
            return self.transaction(action)

    def transaction(self, action):
        self.db.execute("begin immediate")
        try:
            result = action()
            self.db.execute("commit")
            return result
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("rollback")
            raise

    def leave_file(self, error):
        """Continue in memory with the run's description and the calls still in progress."""
        memory = open_memory()
        mine = "(select id from processes where run = ?)"
        for table, where in (("runs", "id = ?"), ("processes", "run = ?"), ("functions", f"process in {mine}"),
                             ("calls", f"status = 'running' and process in {mine}")):
            for row in self.db.execute(f"select * from {table} where {where}", (self.run_id,)):
                memory.execute(f"insert into {table} values ({','.join('?' * len(row))})", row)
        self.problem = f"writing to {self.path} failed ({error}); calls recorded before that are in the file"
        self.db.close()
        self.path, self.db = None, memory
        self.save_errors()

    def hello(self, info):
        """Add a process, and the run itself for the first one."""
        self.flush()
        command = json.dumps(info["command"])

        def add():
            self.db.execute(
                "insert or ignore into runs (id, started, command, directory, mode, python) values (?,?,?,?,?,?)",
                (self.run_id, info["time"], command, info["directory"], info["mode"], info["python"]))
            self.db.execute("update runs set ended = null where id = ?", (self.run_id,))
            return self.db.execute(
                "insert into processes (run, pid, parent_pid, command, started, status)"
                " values (?,?,?,?,?,'running')",
                (self.run_id, info["pid"], info["parent_pid"], command, info["time"])).lastrowid
        process = Process(self.write(add), info["time"] - info["clock"])
        if self.problem:
            self.save_errors()
        return process

    def event(self, process, event):
        """Take in an event. flush() stores it."""
        kind, number, *rest = event
        id = process.base + number
        if kind == "start":
            parent, thread, task, function, args, via, t = rest
            row = [
                id, process.id, parent and process.base + parent, thread, task, process.base + function,
                json.dumps(args), json.dumps([process.base + f for f in via]) if via else None,
                t + process.offset, "running", None, None, None, None]
            process.received += 1
            process.last_id = max(process.last_id, number)
            process.open.add(id)
            self.new[id] = row
        elif kind == "end":
            status, output, t, active, yields = rest
            end = [status, json.dumps(output), t + process.offset, active, yields]
            process.open.discard(id)
            if id in self.new:
                self.new[id][9:] = end
            else:
                self.ended.append([*end, id])
        elif kind == "func":
            module, name, file, line = rest
            self.functions.append((id, process.id, module, name, file, line))
        elif kind == "bye":
            process.last_id = number

    def flush(self):
        if not (self.functions or self.new or self.ended):
            return

        def store():
            self.db.executemany("insert into functions values (?,?,?,?,?,?)", self.functions)
            self.db.executemany(f"insert into calls values ({','.join('?' * 14)})", self.new.values())
            self.db.executemany(
                "update calls set status=?, output=?, end=?, active=?, yields=? where id=?", self.ended)
        self.write(store)
        self.functions, self.new, self.ended = [], {}, []
        if self.path is None:
            self.limit_size()

    def close_process(self, process, finished):
        """Record the end of a process. Without a goodbye, calls in progress mean it crashed."""
        self.flush()
        now = time.time_ns()
        status = "finished" if finished else "crashed" if process.open else "exited"

        def close():
            self.db.executemany("update calls set status='interrupted' where id=?", [(id,) for id in process.open])
            self.db.execute("update processes set ended=?, status=? where id=?", (now, status, process.id))
        self.write(close)
        self.save_dropped(process)

    def save_dropped(self, process):
        # Every call gets the next number, sent or not, so missing numbers are dropped calls.
        def save():
            self.db.execute("update processes set dropped=? where id=?",
                            (process.last_id - process.received, process.id))
            self.db.execute("update runs set dropped=(select sum(dropped) from processes where run=runs.id)"
                            " where id=?", (self.run_id,))
        self.write(save)

    def end_run(self):
        self.write(lambda: self.db.execute("update runs set ended=? where id=?", (time.time_ns(), self.run_id)))

    def unreadable(self):
        self.bad_lines += 1
        self.save_errors()

    def save_errors(self):
        errors = [self.problem] if self.problem else []
        if self.bad_lines:
            errors.append(f"{self.bad_lines} events could not be read")
        self.write(lambda: self.db.execute("update runs set errors=? where id=?", ("; ".join(errors), self.run_id)))

    def limit_size(self):
        """Remove the calls that finished first while the data is over the limit."""
        done = "status not in ('running', 'interrupted')"
        while self.size() > self.max_bytes:
            count = self.db.execute(f"select count(*) from calls where {done}").fetchone()[0]
            if not count:
                return
            removed = self.db.execute(
                f"delete from calls where id in (select id from calls where {done} order by end limit ?)",
                (count // 10 + 1,)).rowcount
            self.db.execute("update runs set removed = removed + ? where id = ?", (removed, self.run_id))

    def size(self):
        def pragma(name):
            return self.db.execute(f"pragma {name}").fetchone()[0]
        return (pragma("page_count") - pragma("freelist_count")) * pragma("page_size")

    def snapshot(self):
        return self.db.serialize()

    def close(self):
        self.db.close()


def open_memory():
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.executescript(SCHEMA)
    return db


def use_wal(db):
    """Let the file be read while a run is in progress."""
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        try:
            return db.execute("pragma journal_mode = wal")
        except sqlite3.OperationalError as e:  # SQLite does not always wait here if the file is in use
            if e.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > deadline:
                raise
        time.sleep(0.01)


def open_file(path):
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))  # only the user may read new files
    db = sqlite3.connect(path, isolation_level=None, timeout=LOCK_TIMEOUT)
    try:
        db.execute("begin immediate")  # another run may be creating the same file
        if db.execute("select count(*) from sqlite_master").fetchone()[0] == 0:
            for statement in SCHEMA.split(";"):
                db.execute(statement)
        ours = (db.execute("pragma application_id").fetchone()[0], db.execute("pragma user_version").fetchone()[0])
        db.execute("commit")
        if ours != (APPLICATION_ID, SCHEMA_VERSION):
            raise sqlite3.DatabaseError("not a compatible calltape file")
        use_wal(db)
        db.execute("pragma synchronous = normal")
        return db
    except BaseException:
        db.close()
        raise
