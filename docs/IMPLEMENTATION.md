# calltape: Implementation design

| | |
|---|---|
| Status | Approved; the build plan is done except for the first run of CI and the first release |
| Date | 2026-12-12 |
| Implements | [REQUIREMENTS.md](REQUIREMENTS.md) (IDs such as COL-5 refer to it) |

Choices marked **Measured** were tested on Python 3.15.3 on an Apple M1 Pro. Everything else is design that the build still has to prove.

## 1. Overview

```
 Traced program                              Collector (separate process)
┌──────────────────────────────┐            ┌─────────────────────────────┐
│ startup hook reads settings  │            │ reader thread → queue       │
│ sys.monitoring → tracer      │   Unix     │ writer → SQLite             │
│ capture: values → JSON       │──socket───▶│   in memory, or a file      │
│ transport: send immediately  │            │ stays 30 min after the end  │
└──────────────────────────────┘            └──────────────┬──────────────┘
        child processes connect to the same socket         │ snapshot
                                                  calltape show / export
```

Five choices shape everything else:

1. **Python's `sys.monitoring` finds the calls.** No source rewriting or function wrapping.
2. **Each event is sent as it happens.** Once the operating system has it, killing the program cannot lose it.
3. **The collector always stores data in SQLite**, either in memory or in a file. There is one schema and one set of queries.
4. **The first traced call starts the collector.** Commands such as `pip` run with `CALLTAPE_MODE` set never start one.
5. **`calltape run` only sets environment variables and then becomes the program.** Both activation methods use the same code path.

## 2. Package layout

```
src/calltape/
  __init__.py     tag(), __version__
  _boot.py        startup hook: check the mode, load the rest only if tracing
  _session.py     connect the parts and start tracing in this process
  _config.py      read and validate settings
  _tracer.py      monitoring callbacks, scope, parent links, timing
  _errors.py      tell calltape's own errors from the program's
  _capture.py     values → JSON, limits, redaction
  _transport.py   socket, drop policy, starting the collector, fork handling
  _collector.py   reader, writer, linger, snapshot and stop commands
  _store.py       schema, writes, memory cap
  _view.py        call tree, slowest, errors, export
  cli.py          command line
calltape.pth      one line that runs _boot.main()
tests/
```

Only `calltape.tag`, the CLI, the settings and the export format are public. Modules starting with `_` can change at any time.

The build backend is Hatchling, because it can place `calltape.pth` at the top of the wheel. It is needed only for building; calltape has no runtime dependencies.

## 3. Activation

### Startup hook

`calltape.pth` contains one line:

```python
import calltape._boot; calltape._boot.main()
```

`main()` returns immediately unless `CALLTAPE_MODE` is set to something other than `off`. It also skips the `calltape` command itself. Any failure inside it prints one warning and lets the program run untraced.

When tracing is on, the hook loads about 25 standard library modules before the program starts. **Known limit:** a project file with the same name as one of them, such as `signal.py` or `types.py`, is ignored in favour of Python's own. Such names already cause trouble without calltape. Less unusual names, such as `resource.py` and `queue.py`, are safe and tested.

**Measured:** tracing adds about 13 ms to startup, and `calltape run` about 35 ms in total.

**Measured:** the hook adds about 0.2 ms to each Python start when tracing is off. Python 3.15's new `.start` file works too, but adds about 5 ms because it loads more of the standard library. Lines in `.pth` files work through Python 3.17 and are ignored from 3.18, so we ship `.pth` now and add a `.start` file before supporting 3.18.

### `calltape run`

1. Merge options with the environment and validate them, including whether an existing database is compatible. Exit with an error if anything is wrong.
2. Check that the startup hook ran in this interpreter. If not, explain why and exit.
3. Set the `CALLTAPE_*` variables and call `os.execve` with `python script.py args...`.

The program replaces the CLI and keeps its process ID, so arguments, signals, streams and exit codes behave normally without any extra code.

### Settings

| Variable | `run` option | Default |
|---|---|---|
| `CALLTAPE_MODE` | `--mode` | `off`; `run` uses `all` |
| `CALLTAPE_DB` | `--db` | none |
| `CALLTAPE_ROOT` | `--root` | current directory |
| `CALLTAPE_INCLUDE`, `CALLTAPE_EXCLUDE` | `--include`, `--exclude` (repeatable) | none |
| `CALLTAPE_REDACT` | `--redact` (repeatable) | added to the built-in names |
| `CALLTAPE_MAX_VALUE` | `--max-value` | 2048 characters |
| `CALLTAPE_MAX_MEMORY` | `--max-memory` | `256MB`; a unit is required, and the minimum is `1MB` |

List variables are comma-separated. `CALLTAPE_RUN` is internal: it holds the socket path so that child processes join the same run. `CALLTAPE_ROOT` is set to the full path for the same reason. Code given with `python -c` is not traced, because it has no file in the project.

## 4. Tracing

### Events

| Event | Action |
|---|---|
| `PY_START` | Check scope, capture arguments, send `start` |
| `PY_RETURN` | Capture the output, send `end` |
| `PY_UNWIND` | Capture the exception, send `end` |
| `PY_YIELD` | Pause the call |
| `PY_RESUME`, `PY_THROW` | Resume the call |

- **`all` mode** turns these on globally. The first time an out-of-scope function runs, the callback returns `DISABLE`, and Python stops reporting that location.
- **`tagged` mode** turns them on only for tagged functions. `@calltape.tag` returns the **same function object**, not a wrapper. If another decorator wrapped the function, the original inside is tagged. This means there is nothing to change its signature or slow it down when tracing is off.
- `PY_UNWIND` and `PY_THROW` are always global, because Python 3.12 cannot enable them per function.
- The tracer uses monitoring tool ID 3 or 4, then the profiler ID. This leaves debuggers and coverage tools alone. If none is free, it warns and does not trace.

### Scope in `all` mode

A function is traced if it passes these checks, cached per code object:

1. It is a real function, not a module body, class body, generator expression or a hidden function Python generates for annotations.
2. Its module does not match an exclude pattern.
3. Its module matches an include pattern, **or** its file is under the root and outside the standard library, `site-packages`, the virtual environment and calltape itself.

A pattern matches a module and everything below it: both `requests` and `requests.*` cover `requests.api`. Tagged functions are always traced.

### Parent links and the call stack

Each thread keeps a stack of active calls. The parent of a new call is the top of that stack. A yield or an `await` that suspends removes the call from the stack, and resuming puts it back, which keeps concurrent tasks separate.

In `tagged` mode, the tracer also walks back from a new call to its nearest tagged ancestor. It records the untagged project functions on the way in a `via` field, up to 100 frames. This fills the gaps required by REC-2.

### Timing

Two durations are recorded with `time.perf_counter_ns`:

- **Duration:** start to finish, including time suspended.
- **Active time:** only while the call or something it called was running.

Self time is active time minus the active time of direct children. Using active time prevents wrong or negative results for generators and async functions.

## 5. Capturing values

Capture produces JSON and never runs user code.

| Value | Recorded as |
|---|---|
| `None`, `bool`, `int`, `float`, `str` | The JSON value; very large integers and non-finite floats are described in text |
| `list`, `dict` with text keys | JSON array or object |
| `tuple`, `set`, `bytes`, other dictionaries | `{"$type": "tuple", "$value": [...]}` |
| Object with attributes | `{"$type": "module.Class", "$attrs": {...}}` |
| Subclass of a built-in type (named tuple, text enum) | As above, with the plain value in `"$value"` |
| Function, class or module | `{"$type": "function", "$name": "..."}` |
| Exception | `{"$type": "ValueError", "$args": [...]}` |
| Anything else (files, generators, arrays) | `{"$type": "module.Class"}` |
| Shortened value | Includes `"$truncated": true` |
| Sensitive value | `"[REDACTED]"` |

- Types are checked exactly (`type(v) is dict`), because a subclass could override its methods.
- Attributes are read from the instance dictionary and slots directly, so properties and `__getattr__` never run.
- A size budget is spent while walking the value, so a huge list costs no more than the limit. Depth is limited to 4 and containers to 50 items.
- Names are compared in lower case with `-` treated as `_`, and match if they **contain** a sensitive word. This can hide harmless values, such as `max_tokens`; that is the safer mistake.
- The same rule applies to the recorded command line, so `--password x` is hidden.
- Exceptions are recorded as type, arguments and up to 20 traceback lines (file, line, function). `str(exc)` is not called because it can run user code.

If capture fails, for example because another thread changed a dictionary, the value becomes `{"$error": "RuntimeError"}` and the call is still recorded.

**Known limit:** NumPy arrays and pandas objects show little more than their type in the first version.

## 6. Sending events

### Format

Events are JSON, one per line, over a Unix socket (on Windows, a local TCP connection; see section 7). The first line identifies the process.

| Event | Contents |
|---|---|
| `hello` | Protocol version, process ID, parent process ID, command, directory, mode, Python version, clocks |
| `func` | Function number, module, name, file, line; sent once per function |
| `start` | Call ID, parent ID, thread, task, function number, arguments, `via`, time |
| `end` | Call ID, status, output, time, active time, yield count |
| `bye` | Sent on normal exit, with the last call ID |

When a connection closes, calls still open are marked `interrupted`, and the process gets a status:

| Status | Meaning |
|---|---|
| `finished` | It said `bye` |
| `crashed` | No `bye`, and calls were in progress |
| `exited` | No `bye`, but no call was in progress: for example `os._exit`, or killed between calls |

### When the collector falls behind

When the socket is full, sending waits up to 250 ms for room. This matters on Linux, where sockets hold much less than on macOS. After a wait that did not help, sending stops waiting until there is room again, so a frozen collector costs 250 ms once. Then:

- **New calls are dropped whole.** A call is never half recorded. Every call takes the next number whether or not it is sent, so the collector counts dropped calls from the gaps.
- **The end of a call already started is kept** and sent first when there is room. This list stays small, because only calls in progress can be on it.
- Calls made by a dropped call attach to its nearest recorded ancestor.

If the collector is gone, the tracer turns monitoring off and prints one warning. On normal exit, the final send waits at most 1 second, then warns that the latest calls may be missing.

**Known limit:** if a program is killed while the socket is full, the calls dropped just before that cannot be counted. Views must therefore say that a run without a `bye` may be missing its latest calls.

### Protecting the program

| Hazard | Handling |
|---|---|
| A signal handler or `__del__` runs while the tracer is working | Python reports no events during a callback, so lines never mix. Calls made by that handler at that moment are not recorded |
| A signal handler raises an exception, such as a timeout, while a call is being recorded | It is passed on to the program, and the traced function ends with it. calltape's own errors are told apart by where they were raised, and never leave it |
| `os.fork` | The child closes the inherited socket, resets its state and opens its own connection |
| A program closes all file descriptors to become a daemon | The socket uses a high descriptor number, so the program is very unlikely to reuse it and receive trace data. Tracing stops in that process, with a warning |
| A program calls `os.wait()` | The collector is launched so that it is not the program's child. **Measured:** it is invisible to `os.wait()`, and launching takes about 4 ms |
| Something reads the program's output through a pipe | The collector does not inherit the output streams |

## 7. Collector

### Lifecycle

1. The run ID is chosen when the program starts and passed to child processes. On the first traced call in any of them, that process creates the listening socket and launches the collector; the others connect to it. A process waits for the collector to answer before it continues. Otherwise a busy program would fill the socket while the collector starts. **Measured:** this adds about 30 ms to the first traced call, once.
2. The collector runs in its own session, ignores Ctrl+C and hang-up, and has tracing turned off so it cannot trace itself.
3. The run ends when the last traced process disconnects.
4. With a database, the collector finishes writing and exits about a second later. Without one, it stays for **30 minutes**, then exits. `calltape stop` ends it sooner.

Sockets are in `/tmp/calltape-<user id>/`, named by run ID. Only the user can access the directory (mode 0700). calltape refuses to use it if it has another owner or looser permissions. If a collector fails, it leaves the reason in a `.log` file next to its socket. This folder is how the CLI finds collectors and how other users are kept out (COL-9).

### Windows

Python on Windows has no Unix sockets, cannot hand a socket to a new process with `pass_fds`, and has no `fork`. So on Windows:

- The folder is `calltape` in the user's temporary folder, which only the user can access. The `.sock` path is an ordinary file.
- The first process to create that file, empty and exclusively, starts the collector. The collector listens on a random port on `127.0.0.1` and writes the port and a random token into the file. The other processes wait while the file is empty.
- Every connection sends the token first, and the collector closes connections that do not. Any local user can reach a local port, so the token, readable only by the user, is what keeps them out (COL-9).
- The collector is started with its own hidden console, in its own process group, and outside the terminal's job when Windows allows it.
- `calltape run` cannot replace itself with the program, so it runs the program as a child, ignores Ctrl+C itself, and exits with the program's code.
- A `--db` file gets the permissions of its folder; Windows ignores the Unix file mode.
- The protections against `fork`, signal handlers that raise, and programs that close all descriptors are not needed there: Windows has no `fork` or timer signals, and sockets are not file descriptors.

### Reading and writing

A reader thread empties the sockets into a queue. The main thread parses events and writes them in batches, with one transaction per batch.

**Measured** with 300,000 calls sent by a simplified producer at full speed:

| | In memory | File |
|---|---|---|
| Calls stored per second | about 150,000 | about 75,000 |
| Largest backlog | 16 MB | 26 MB |
| Calls dropped | 0 | 0 |

The tracer itself produces at most about 160,000 calls per second, so only a long, tight loop can outrun the collector. A quarter of the memory cap is for the backlog and the rest for the database. When the backlog is full, the reader pauses, the socket fills and the drop policy in section 6 applies.

## 8. Storage

| Table | Contents |
|---|---|
| `runs` | ID, start and end time, command, directory, mode, status, dropped and removed counts, collector errors |
| `processes` | ID, run, process ID, parent process ID, status |
| `functions` | ID, process, module, name, file, line |
| `calls` | ID (process and call number combined), process, parent, thread, task, function, arguments, `via`, start, status, output, end, active time, yields |

- Arguments, outputs and `via` are JSON text.
- **Files** use write-ahead logging, so they can be read during a run, and are created readable only by the user. Events are committed as soon as there are no more waiting, and at least every 100 ms under load. Several runs can write to one file at once.
- **Memory cap:** when in-memory data passes its limit, the 10% of calls that finished first are deleted and counted. Running and interrupted calls are never deleted.
- **Versions:** the file stores calltape's application ID and a schema version. Any other file or version is refused and left unchanged.
- **Write failure:** the collector switches to an in-memory database, taking along the calls still in progress, so none are lost. It records the error and stays for 30 minutes, as it would without a file. Earlier calls remain in the file, and `show --db` says where the rest is. A file locked by another program is retried for 10 seconds first.

## 9. Viewing

For a file, the CLI opens it read-only, after asking the collector to finish writing if the run is still open. This means `show` is complete even right after the program ends. For an in-memory run, the collector sends a copy of its database and the CLI queries that. **Measured:** copying 300,000 small calls (23 MB) takes about 6 ms, not counting socket transfer.

- `show` prints the tree, up to 500 calls by default. `--limit N` changes this, and the output says how many calls are hidden.
- `--errors` shows an error once, at the innermost call, with the calls that led there.
- `--slowest` counts a recursive function's time once, at its outermost call.
- Every view starts with a warning if calls were dropped, removed or interrupted.
- `runs` and `show` without `--db` also find runs in progress that are writing to a file.
- **Measured** on a run of a million calls (83 MB): `show` takes 0.7 s, `--slowest` 1.5 s and `export` 7 s.
- `export` writes `{"format": "calltape", "version": 1, "run": {...}, "processes": [...], "functions": [...], "calls": [...]}`.

## 10. Testing

Most tests run a small sample program in a subprocess and check the stored result, because crashes and startup cannot be tested from inside.

| Acceptance criterion | Main test |
|---|---|
| 1. Both activation methods | Build the wheel, install it in a clean environment, run an untouched program both ways |
| 2. Modes | Compare recorded functions with an exact expected list |
| 3. Call types | Compare full trees for normal, async, generator, threaded, forked and failing code |
| 4. Entry values | Change an argument inside the function |
| 5. Crashes | `kill -9` and a forced segfault, in memory and with a file; no completed call missing |
| 6. Collector failure | Kill and freeze the collector; same output and exit code |
| 7. Redaction | Search the raw database and export for a planted secret |
| 8. Off | No collector process and no socket directory created |

Extra tests cover each hazard in section 6, a full disk, hostile objects whose methods raise, and running alongside `coverage` and `cProfile`. Overhead is measured by a script and reported, but does not fail CI, because shared CI machines are too variable.

CI runs on Python 3.15, on Ubuntu, macOS and Windows. Tests of POSIX-only features, such as `fork` and timer signals, are skipped on Windows.

## 11. Build plan

1. **Done: package, capture and tracer** → criteria 2, 3 (except forked code) and 4 and hostile-object tests pass
2. **Done: transport and collector, in memory** → criteria 3 (forked code), 5 (in memory), 6 and 7 (in memory) and all section 6 hazards pass
3. **Done: hook and `calltape run`** → criteria 1 and 8 pass, and spawned processes join the run
4. **Done: SQLite files, viewing and export** → criterion 5 with files, full disk, version refusal and shared files pass
5. **Files done: README, licence, changelog, contribution guide, CI and release workflows** → still to verify: CI passes; install from TestPyPI works

The prototype was deleted after step 2, because the real tests cover what it showed.

## 12. Decisions from review

- Return values are **not** hidden when the function name looks sensitive. The README warns about this.
- Tests run on Python 3.15 only. The code avoids features newer than 3.12, but 3.12 to 3.14 are untested.
