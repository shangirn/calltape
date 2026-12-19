"""The `calltape` command."""

import argparse
import errno
import os
import sys

from calltape import __version__, _config


def main():
    argv = sys.argv[1:]
    parser = argparse.ArgumentParser(prog="calltape", description="Record Python function calls.")
    parser.add_argument("--version", action="version", version=f"calltape {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run", help="run a program with tracing on",
        usage="calltape run [options] (script.py | -m module) [args ...]")
    run.add_argument("--mode", choices=_config.MODES, help="trace all project functions (default) or only tagged ones")
    run.add_argument("--db", metavar="FILE", help="save the calls in this SQLite file")
    run.add_argument("--root", metavar="DIR", help="project folder (default: the current directory)")
    run.add_argument("--include", metavar="MODULE", action="append", help="also trace this module (repeatable)")
    run.add_argument("--exclude", metavar="MODULE", action="append", help="do not trace this module (repeatable)")
    run.add_argument("--redact", metavar="NAME", action="append", help="also hide values with this name (repeatable)")
    run.add_argument("--max-value", metavar="N", help="characters kept per value (default: 2048)")
    run.add_argument("--max-memory", metavar="SIZE", help="memory for recorded calls (default: 256MB)")

    runs = commands.add_parser("runs", help="list recorded runs")
    show = commands.add_parser("show", help="show the calls of a run")
    export = commands.add_parser("export", help="write a run as JSON")
    commands.add_parser("stop", help="stop collectors of finished programs and discard their calls")
    for command in (show, export):
        command.add_argument("run", nargs="?", metavar="RUN", help="run ID, or the start of one (default: the latest)")
    for command in (runs, show, export):
        command.add_argument("--db", metavar="FILE", help="read this file instead of runs in memory")
    what = show.add_mutually_exclusive_group()
    what.add_argument("--slowest", type=positive, metavar="N", help="show the N slowest functions")
    what.add_argument("--errors", action="store_true", help="show calls that failed or were interrupted")
    show.add_argument("--limit", type=positive, default=500, metavar="N", help="most calls to show (default: 500)")
    export.add_argument("--output", metavar="FILE", required=True, help="file to write, or - for standard output")

    if argv[:1] == ["run"]:
        ours, program = split(argv[1:])
        options = run.parse_args(ours)
        if not program or program == ["-m"]:
            run.error("no program given")
        start(run, vars(options), program)
    else:
        view(parser.parse_args(argv))


def positive(text):
    if not text.isdecimal() or int(text) == 0:
        raise argparse.ArgumentTypeError(f"must be a positive whole number, not {text!r}")
    return int(text)


def view(options):
    import sqlite3

    from calltape import _view

    sys.stdout.reconfigure(errors="replace")
    try:
        if options.command == "stop":
            stopped, busy = _view.stop()
            print(f"Stopped {stopped}." + (f" {busy} still in use." if busy else ""))
            return
        if options.command == "runs":
            lines = _view.runs(options.db)
        else:
            run = _view.open_run(options.db, options.run)
            if options.command == "export":
                return export(run, options)
            if options.slowest:
                lines = _view.slowest(run, options.slowest)
            else:
                lines = (_view.errors if options.errors else _view.tree)(run, options.limit)
        try:
            for line in lines:
                print(line)
            sys.stdout.flush()
        except OSError as e:
            if sys.platform == "win32" and e.errno == errno.EINVAL:
                raise BrokenPipeError from e  # how Windows says that the reader has gone
            raise
    except BrokenPipeError:  # for example `calltape show | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    except (_view.NotFound, ValueError, OSError, sqlite3.Error) as e:
        sys.exit(f"calltape: {e}")


def export(run, options):
    from calltape import _view

    if options.output == "-":
        return _view.export(run, sys.stdout)
    if options.db and os.path.exists(options.output) and os.path.samefile(options.db, options.output):
        raise ValueError("the output file is the database itself")
    with open(options.output, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
        _view.export(run, f)


def split(argv):
    """Separate our options from the program. Each of our options takes one value."""
    i = 0
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-m":
        i += 1 if "=" in argv[i] or argv[i] in ("-h", "--help") else 2
    return argv[:i], argv[i:]


def start(parser, options, program):
    env = dict(os.environ)
    env["CALLTAPE_MODE"] = env.get("CALLTAPE_MODE") or "all"
    for name, value in options.items():
        if value is not None:
            env[f"CALLTAPE_{name.upper()}"] = ",".join(value) if isinstance(value, list) else value
    try:
        _config.read(env)
    except ValueError as e:
        parser.error(str(e))
    if "calltape._boot" not in sys.modules:
        parser.error(
            "the startup hook is not active, so nothing would be recorded. Install calltape with pip in the "
            "environment that runs your program, and do not disable Python's site module.")
    if sys.platform == "win32":
        # Windows cannot replace a process, so run the program and pass on its exit code.
        import signal
        import subprocess

        signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C reaches the program, which decides
        sys.exit(subprocess.run([sys.executable, *program], env=env).returncode)
    # Become the program, so that its arguments, signals, output and exit code are its own.
    os.execve(sys.executable, [sys.executable, *program], env)
