"""Send events from the traced program to the collector.

Every event is handed to the operating system before the traced function
continues, so a crash cannot lose it. When the socket is full, sending waits
briefly for the collector. If that does not help, new calls are dropped without
waiting until there is room again.
"""

import errno
import hmac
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

if sys.platform != "win32":
    import fcntl

from calltape._errors import is_from_program

PROTOCOL = 1
BUFFER = 1 << 20
READY_TIMEOUT = 5
CLOSE_TIMEOUT = 1
FULL_TIMEOUT = 0.25
WINDOWS = sys.platform == "win32"
# Windows Python has no Unix sockets. There the collector listens on a local TCP port,
# and the run's path is a file that holds the port and a secret every connection must send.
DIAL_TIMEOUT = 0.25  # a closed local port takes seconds to refuse on Windows

encode = json.JSONEncoder(separators=(",", ":"), check_circular=False).encode


def folder():
    if os.environ.get("CALLTAPE_FOLDER"):  # for tests
        return os.environ["CALLTAPE_FOLDER"]
    if WINDOWS:
        import tempfile

        return os.path.join(tempfile.gettempdir(), "calltape")  # the temporary folder belongs to the user
    return f"/tmp/calltape-{os.getuid()}"


def new_run_path():
    """A socket path for a new run, in a directory only this user can access."""
    path = folder()
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if WINDOWS:
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError(f"{path} must be a directory")
    elif not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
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
            if WINDOWS:
                select.select([], [self.sock], [], left)
            else:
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
        if WINDOWS:  # sockets are not file descriptors there, so the program cannot reuse them
            self.sock = sock
            self.sock.setblocking(False)
            return
        # A high number keeps clear of programs that close and reuse descriptors.
        limit = os.sysconf("SC_OPEN_MAX")
        limit = min(limit, 1024) if limit > 0 else 1024
        self.sock = socket.socket(fileno=fcntl.fcntl(sock, fcntl.F_DUPFD_CLOEXEC, max(limit - 64, 3)))
        sock.close()
        self.sock.setblocking(False)

    def join(self):
        """Connect to this run's collector, or return None if there is none yet."""
        deadline = time.monotonic() + (READY_TIMEOUT if WINDOWS else 1)
        while True:
            try:
                return dial(self.path)
            except FileNotFoundError:
                return None
            except ConnectionRefusedError:  # another process is about to listen, or it died
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)

    def launch(self):
        """Start the collector, unless another process of this run just did."""
        if WINDOWS:
            return self.launch_on_windows()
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
            return dial(self.path)

    def launch_on_windows(self):
        # Creating the empty file decides which process starts the collector. The collector
        # then binds a port and writes it there; until then, other processes wait in join().
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except (FileExistsError, PermissionError):  # PermissionError: the file is being deleted
            if sock := self.join():
                return sock
            raise
        try:
            command = [sys.executable, "-I", "-m", "calltape._collector", "-", self.path, json.dumps(self.options)]
            # Not DETACHED_PROCESS: a virtual environment's python.exe would then open a window for the real one.
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            for extra in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):  # outlive the terminal's job, if allowed
                try:
                    collector = subprocess.Popen(
                        command, creationflags=flags | extra, cwd="/",
                        env={**os.environ, "CALLTAPE_MODE": "off"},
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    )
                    break
                except PermissionError:
                    if not extra:
                        raise
            with collector.stdout:
                if collector.stdout.read(1) != b"\n":
                    raise ConnectionError("the collector did not start")
        except BaseException:
            os.unlink(self.path)  # let the next call try again
            raise
        return dial(self.path)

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
    with dial(path) as sock:
        sock.settimeout(30)
        sock.sendall(encode([command]).encode() + b"\n")
        with sock.makefile("rb") as f:
            (size,) = struct.unpack("!Q", f.read(8))
            return f.read(size)


def dial(path):
    """Connect to a collector. FileNotFoundError: there is none; ConnectionRefusedError: not ready, or gone."""
    if not WINDOWS:
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.connect(path)
        except BaseException:
            sock.close()
            raise
        return sock
    try:
        with open(path, "rb") as f:
            port, token = read_address(f.read())
    except PermissionError:  # the file is being deleted
        raise ConnectionRefusedError(f"{path} is being removed") from None
    if not port:
        raise ConnectionRefusedError("the collector is starting")
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=DIAL_TIMEOUT)
    except TimeoutError:
        raise ConnectionRefusedError(f"no collector on port {port}") from None
    try:
        sock.settimeout(None)
        sock.sendall(token + b"\n")
    except BaseException:
        sock.close()
        raise
    return sock


def read_address(data):
    """(port, token) from a run file on Windows, or (None, None) while it is not complete."""
    if not data.endswith(b"\n"):
        return None, None
    port, token = data.split()
    return int(port), token


def check_token(line, token):
    return hmac.compare_digest(line, token + b"\n")


def warn(message):
    try:
        os.write(2, f"calltape: {message}\n".encode())
    except OSError:
        pass
