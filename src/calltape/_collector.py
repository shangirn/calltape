"""The collector process: receives events and keeps them after the program is gone.

Run as: python -m calltape._collector LISTENER_FD SOCKET_PATH OPTIONS_JSON
"""

import json
import os
import queue
import selectors
import signal
import socket
import struct
import sys
import threading
import time
import traceback

from calltape import _view
from calltape._store import Store
from calltape._transport import BUFFER, PROTOCOL

READ = 1 << 20
FIRST_CONNECTION_TIMEOUT = 60
FILE_LINGER = 1  # seconds; saves a restart when child processes come one after another
FLUSH_SECONDS = 0.1


class Reader(threading.Thread):
    """Empties the sockets quickly, so that the program does not have to drop calls.

    Puts (connection, what, data) in the queue. `what` is "open", "data" or "close" for
    a traced program, or the command for a `request()`.
    """

    def __init__(self, listener, max_backlog):
        super().__init__(daemon=True)
        self.listener = listener
        self.max_backlog = max_backlog
        self.queue = queue.SimpleQueue()
        self.added = self.taken = 0  # bytes; each is changed by one thread only
        self.selector = selectors.DefaultSelector()

    def run(self):
        try:
            self.loop()
        except Exception as e:
            self.queue.put((None, "failed", e))

    def loop(self):
        self.listener.setblocking(False)
        self.selector.register(self.listener, selectors.EVENT_READ)
        while True:
            while self.added - self.taken > self.max_backlog:
                time.sleep(0.005)  # the sockets fill up, and programs start dropping calls
            for key, _ in self.selector.select():
                if key.fileobj is self.listener:
                    self.accept()
                elif key.data:
                    self.read(key.fileobj)
                else:
                    self.greet(key.fileobj)

    def accept(self):
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return
        conn.setblocking(False)
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, BUFFER)
        except OSError:
            pass  # macOS refuses this if the other side has already left
        self.selector.register(conn, selectors.EVENT_READ, data=False)

    def greet(self, conn):
        """Read the first line, which says who is connecting."""
        try:
            first = conn.recv(READ, socket.MSG_PEEK)
            end = first.find(b"\n") + 1
            if first and not end:
                return
            command, *info = json.loads(conn.recv(end))
            if command == "hello" and info[0]["protocol"] != PROTOCOL:
                raise ValueError("another version of calltape")
        except BlockingIOError:
            return
        except (OSError, ValueError, TypeError, LookupError):
            self.selector.unregister(conn)
            conn.close()
            return
        if command == "hello":
            self.selector.modify(conn, selectors.EVENT_READ, data=True)
            self.queue.put((conn, "open", info[0]))
            try:
                conn.send(b"\n")
            except OSError:
                pass  # it is already gone; reading will notice
        else:
            self.selector.unregister(conn)
            # Include everything that programs have sent up to now.
            for key in list(self.selector.get_map().values()):
                if key.data:
                    for _ in range(64):
                        if not self.read(key.fileobj):
                            break
            self.queue.put((conn, command, None))

    def read(self, conn):
        try:
            data = conn.recv(READ)
        except BlockingIOError:
            return False
        except OSError:
            data = b""
        if not data:
            self.selector.unregister(conn)
            conn.close()
            self.queue.put((conn, "close", None))
            return False
        self.added += len(data)
        self.queue.put((conn, "data", data))
        return True


class Collector:
    def __init__(self, listener, path, options):
        self.path = path
        self.linger = options["linger"]
        # A quarter for events waiting to be stored, the rest for a database in memory.
        self.max_memory = options["max_memory"]
        self.store = Store(os.path.basename(path).removesuffix(".sock"), self.max_memory * 3 // 4, options["db"])
        self.reader = Reader(listener, self.max_memory // 4)
        self.flushed = self.buffered = 0
        self.programs = {}  # connection -> [Process, incomplete line, said goodbye?]
        self.deadline = time.monotonic() + FIRST_CONNECTION_TIMEOUT

    def run(self):
        self.reader.start()
        while True:
            timeout = None if self.programs else max(self.deadline - time.monotonic(), 0)
            try:
                item = self.reader.queue.get(timeout=timeout)
            except queue.Empty:
                # From here a new process starts its own collector. Serve any that just connected.
                self.unlink()
                try:
                    item = self.reader.queue.get(timeout=0.2)
                except queue.Empty:
                    return self.store.close()
            if self.handle(*item) == "stop":
                self.unlink()
                return self.store.close()

    def handle(self, conn, what, data):
        if what == "data":
            self.data(conn, data)
        elif what == "open":
            self.programs[conn] = [self.store.hello(data), b"", False]
        elif what == "close":
            process, _, finished = self.programs.pop(conn)
            self.store.close_process(process, finished)
            if not self.programs:
                self.store.end_run()
                self.deadline = time.monotonic() + (FILE_LINGER if self.store.path else self.linger)
        elif what in ("info", "snapshot", "sync"):
            self.store.flush()
            for process, *_ in self.programs.values():
                self.store.save_dropped(process)
            if what == "info":
                info = _view.summary(self.store.db, self.store.run_id)
                self.store.db.row_factory = None
                self.reply(conn, json.dumps({**info, "db": self.store.path}).encode())
            elif what == "snapshot":
                self.reply(conn, self.store.snapshot())
            else:
                self.reply(conn, b"file" if self.store.path else b"memory")
        elif what == "stop":
            self.reply(conn, b"busy" if self.programs else b"stopped")
            return None if self.programs else "stop"
        elif what == "failed":
            raise data
        else:
            conn.close()

    def data(self, conn, data):
        program = self.programs[conn]
        *lines, program[1] = (program[1] + data).split(b"\n")
        try:
            events = json.loads(b"[" + b",".join(lines) + b"]")
        except ValueError:
            events = []
            for line in lines:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    self.store.unreadable()
        for event in events:
            try:
                self.store.event(program[0], event)
                program[2] |= event[0] == "bye"
            except (ValueError, TypeError, IndexError):
                self.store.unreadable()
        # Under load, let events pile up for a moment: large transactions are much faster.
        self.buffered += len(data)
        if (self.reader.queue.empty() or time.monotonic() - self.flushed > FLUSH_SECONDS
                or self.buffered > self.max_memory // 16):
            self.store.flush()
            self.flushed, self.buffered = time.monotonic(), 0
        self.reader.taken += len(data)

    def reply(self, conn, data):
        try:
            conn.settimeout(10)
            conn.sendall(struct.pack("!Q", len(data)) + data)
        except OSError:
            pass
        conn.close()

    def unlink(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def main():
    sys.setswitchinterval(0.0005)  # let the reader in quickly while the other thread is storing
    fd, path, options = int(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
    for sig in (signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    try:
        Collector(socket.socket(fileno=fd), path, options).run()
    except Exception:
        # There is no terminal to print to, so leave the reason next to the socket.
        with open(path.removesuffix(".sock") + ".log", "w") as f:
            traceback.print_exc(file=f)
        raise


if __name__ == "__main__":
    main()
