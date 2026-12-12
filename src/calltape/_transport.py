"""Send events from the traced program to the collector.

Every event is handed to the operating system before the traced function
continues, so a crash cannot lose it. When the socket is full, sending waits
briefly for the collector. If that does not help, new calls are dropped without
waiting until there is room again.
"""

import errno
import fcntl
import json
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

from calltape._errors import is_from_program

PROTOCOL = 1
BUFFER = 1 << 20
READY_TIMEOUT = 5
CLOSE_TIMEOUT = 1
FULL_TIMEOUT = 0.25

encode = json.JSONEncoder(separators=(",", ":"), check_circular=False).encode


def folder():
    return os.environ.get("CALLTAPE_FOLDER") or f"/tmp/calltape-{os.getuid()}"  # the variable is for tests


def new_run_path():
    """A socket path for a new run, in a directory only this user can access."""
    path = folder()
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"{path} must be a directory that only you can access")
    return f"{path}/{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}.sock"


class Transport:
    def __init__(self, path, hello, on_lost, options):
        """`hello()` describes this process; `options` are passed to the collector."""
        self.path = path
        self.hello = hello
        self.on_lost = on_lost
        self.options = options
        self.reset()

    def reset(self):
        self.lock = threading.RLock()  # reentrant: a signal handler may fork during a send
        self.sock = None
        self.dead = False
        self.stalled = False  # the last wait was in vain
        # What is being sent, and how much of it was sent in each step. Usually done at once;
        # otherwise it holds the rest of a line, and ends of calls that must not be lost.
        self.out = (b"", [])

    def send(self, event):
        """Return False if the event was dropped. The end of a call never is."""
        data = encode(event).encode() + b"\n"
        keep = event[0] == "end"
        with self.lock:
            if self.dead:
                return False
            try:
                if self.sock is None:
                    self.connect()
                if self.out[0] and (rest := self.drain()):
                    if keep:
                        self.out = (rest + data, [])
                    return keep
                self.out = (data, [])
                rest = self.drain()
                if len(rest) == len(data) and not keep:
                    self.out = (b"", [])
                    return False
                return True
            except OSError as e:
                if is_from_program(e):
                    raise
                self.lose(e)
                return False

    def drain(self):
        """Send what is in `out`, and return what is left.

        A signal handler may raise between any two steps here. So that nothing is ever sent
        twice, sending and noting how much was sent is one step: a single call into C.
        """
        data, sent = self.out
        deadline = None
        while True:
            rest = data[sum(sent):]
            if not rest:
                self.out = (b"", [])
                self.stalled = False
                return rest
            try:
                sent.extend(map(self.sock.send, (rest,)))
                continue
            except BlockingIOError:
                pass
            deadline = deadline or time.monotonic() + FULL_TIMEOUT
            left = deadline - time.monotonic()
            if self.stalled or left <= 0:
                self.stalled = True
                return rest
            poll = select.poll()
            poll.register(self.sock, select.POLLOUT)
            poll.poll(left * 1000)

    def lose(self, error):
        self.dead = True
        if self.sock is not None:
            if error.errno == errno.EBADF:
                self.sock.detach()  # the program closed our descriptor and may have reused it
            else:
                self.sock.close()
        self.on_lost()
        warn(f"tracing stopped, the collector is not available ({error})")

    def connect(self):
        sock = self.join() or self.launch()
        sock.settimeout(READY_TIMEOUT)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, BUFFER)
        sock.sendall(encode(["hello", self.hello()]).encode() + b"\n")
        if sock.recv(1) != b"\n":  # wait until the collector is reading
            raise ConnectionError("the collector did not start")
        # A high number keeps clear of programs that close and reuse descriptors.
        limit = os.sysconf("SC_OPEN_MAX")
        limit = min(limit, 1024) if limit > 0 else 1024
        self.sock = socket.socket(fileno=fcntl.fcntl(sock, fcntl.F_DUPFD_CLOEXEC, max(limit - 64, 3)))
        sock.close()
        self.sock.setblocking(False)

    def join(self):
        """Connect to this run's collector, or return None if there is none yet."""
        deadline = time.monotonic() + 1
        while True:
            sock = socket.socket(socket.AF_UNIX)
            try:
                sock.connect(self.path)
                return sock
            except FileNotFoundError:
                sock.close()
                return None
            except ConnectionRefusedError:  # another process is about to listen, or it died
                sock.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)

    def launch(self):
        """Start the collector, unless another process of this run just did."""
        with socket.socket(socket.AF_UNIX) as listener:
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, BUFFER)
                listener.bind(self.path)
                listener.listen(128)
                # The shell exits at once, so the collector is never the program's child.
                shell = subprocess.Popen(
                    ["/bin/sh", "-c", '"$@" &', "sh", sys.executable, "-I", "-m", "calltape._collector",
                     str(listener.fileno()), self.path, json.dumps(self.options)],
                    pass_fds=[listener.fileno()], start_new_session=True, cwd="/",
                    env={**os.environ, "CALLTAPE_MODE": "off"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except BaseException as e:
                if listener.getsockname() == self.path:
                    os.unlink(self.path)  # perhaps a signal handler raised; let the next call try again
                elif isinstance(e, OSError) and e.errno in (errno.EADDRINUSE, errno.EEXIST):
                    if sock := self.join():
                        return sock
                raise
            shell.wait()
            sock = socket.socket(socket.AF_UNIX)
            sock.connect(self.path)
            return sock

    def close(self, last_call_id):
        with self.lock:
            if self.sock is None or self.dead:
                return
            self.dead = True
            try:
                self.sock.settimeout(CLOSE_TIMEOUT)
                self.sock.sendall(self.out[0][sum(self.out[1]):] + encode(["bye", last_call_id]).encode() + b"\n")
                self.sock.close()
            except OSError:
                warn("the collector did not respond at exit, so the latest calls may not be recorded")

    # --- fork ------------------------------------------------------------------

    def before_fork(self):
        self.lock.acquire()

    def after_fork_in_parent(self):
        self.lock.release()

    def after_fork_in_child(self):
        if self.sock is not None and not self.dead:
            self.sock.close()  # otherwise the collector would not notice the parent's end
        self.reset()


def request(path, command):
    """Send a command to a collector: "info", "snapshot", "sync" or "stop"."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(30)
        sock.connect(path)
        sock.sendall(encode([command]).encode() + b"\n")
        with sock.makefile("rb") as f:
            (size,) = struct.unpack("!Q", f.read(8))
            return f.read(size)


def warn(message):
    try:
        os.write(2, f"calltape: {message}\n".encode())
    except OSError:
        pass
