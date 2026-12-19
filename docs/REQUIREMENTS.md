# calltape: Requirements

| | |
|---|---|
| Status | Approved |
| Date | 2026-12-12 |
| Package / import / command name | `calltape` |
| Design | [IMPLEMENTATION.md](IMPLEMENTATION.md) |

## 1. Summary

calltape records what a Python program's functions do while it runs: arguments, call stack, output and time taken. You install it into a virtual environment and turn it on from the command line or with an environment variable.

Recorded data is held in memory by a separate process, so it survives a crash of the traced program. It can also be streamed to a SQLite file.

The main use is **development and debugging**. Detail matters more than speed, but tracing must never change what the program does.

## 2. Decisions made

| Topic | Decision |
|---|---|
| Name | `calltape`. The original name, `unshadow`, belongs to an active, unrelated PyPI project. |
| Activation | CLI wrapper and environment variable |
| Modes | `all` and `tagged` (`off` when not set) |
| Scope of `all` | The user's project code only, adjustable with patterns |
| Crash safety | Separate collector process |
| Persistent storage | SQLite |
| In-memory data | Kept for 30 minutes after the program ends |
| Viewing | Terminal commands and JSON export |
| Python | Written for 3.12 and later; tested on 3.15 only |
| Platforms | macOS, Linux and Windows |
| Licence and repository | MIT, public at github.com/shangirn/calltape |

Items marked **(assumed)** below are defaults I chose that have not been confirmed.

## 3. How it is used

```bash
pip install calltape

# Trace all project functions; keep the data in memory
calltape run --mode all app.py --port 8000

# Trace only tagged functions; also stream to SQLite
calltape run --mode tagged --db traces.db app.py

# The same, through the environment
CALLTAPE_MODE=tagged CALLTAPE_DB=traces.db python app.py

# Look at the results
calltape show
calltape export --output run.json
```

```python
import calltape

@calltape.tag
def charge(order_id, amount):
    ...
```

## 4. Functional requirements

### 4.1 Activation

- **ACT-1** `calltape run [options] script.py [args...]` and `calltape run [options] -m module [args...]` run a program with tracing on and no code changes.
- **ACT-2** The program sees the same `sys.argv`, working directory, standard streams and exit code as it would without calltape.
- **ACT-3** Setting `CALLTAPE_MODE` to `all` or `tagged` turns tracing on for a normal `python app.py`, even if the program never imports calltape.
- **ACT-4** If `CALLTAPE_MODE` is unset or `off`, no collector starts and nothing is recorded.
- **ACT-5** Command-line options override environment variables. `calltape run` without `--mode` or `CALLTAPE_MODE` uses `all` **(assumed)**.
- **ACT-6** An invalid setting produces a clear error. `calltape run` exits before starting the program; with environment activation, the program runs untraced after a warning.

> **Consequence of ACT-3:** the package must install a small startup hook that Python runs each time an interpreter starts in that environment. It ships as a `.pth` file, which works through Python 3.17. Python 3.18 ignores code in `.pth` files, so a `.start` file (PEP 829) must be added before supporting it. It must do nothing beyond checking `CALLTAPE_MODE` when tracing is off, and the README must disclose it.

### 4.2 Choosing what is traced

- **SEL-1** In `tagged` mode, only functions marked with `@calltape.tag` are traced.
- **SEL-2** The tag works on functions, methods, static and class methods, async functions and generators. It does not change the function's signature, behaviour or metadata.
- **SEL-3** In `all` mode, every Python function under the project root is traced. The standard library, installed packages and the virtual environment are skipped, even when the virtual environment is inside the project root.
- **SEL-4** The project root is the current working directory by default **(assumed)** and can be set explicitly.
- **SEL-5** Include and exclude patterns on module names adjust the scope of `all`, for example `--include requests.*` or `--exclude myapp.utils.*`. Exclude wins over include.
- **SEL-6** Functions written in C are not traced.

### 4.3 What is recorded

Each call records:

| Field | Notes |
|---|---|
| Run, process, thread and async task | Identify where the call happened |
| Call ID and parent call ID | Rebuild the call tree |
| Function | Module, qualified name, file and line |
| Arguments | Names and values **as they were on entry** |
| Call stack | See REC-2 |
| Output | Return value, or exception type, message and traceback |
| Timing | Start time, total duration and self time (excluding traced child calls) |
| Status | `running`, `returned`, `raised`, `closed` (a generator or coroutine closed early) or `interrupted` |

- **REC-1** The start and the end of a call are sent as separate events. After a crash, calls that never finished appear as `interrupted`, with their arguments.
- **REC-2** In `all` mode the stack comes from the parent links. In `tagged` mode the untagged project functions between two tagged calls are recorded as well, so the stack has no gaps.
- **REC-3** Parent links are correct across threads, concurrent async tasks and generators. Calls in separate tasks never appear nested in each other.
- **REC-4** Duration is wall-clock time from a monotonic clock. For async functions it includes time spent awaiting.
- **REC-5** For generators, the output records completion and the number of items yielded, not every item **(assumed)**. A generator closed early is not reported as an error.
- **REC-6** Child Python processes are recorded under the same run, identified by process ID **(assumed)**.

### 4.4 Capturing values safely

- **VAL-1** Values are converted to a text or JSON-like form inside the traced program at the moment of capture. Live objects are never sent to the collector.
- **VAL-2** Capture must not run user code. Objects that aren't built-in types are shown as their type name and stored attributes, without calling `__repr__` or properties. (Some `__repr__` methods have side effects, such as querying a database.)
- **VAL-3** Capture never consumes iterators, generators, files or streams.
- **VAL-4** Each value has limits on size, nesting depth and item count. Shortened values are marked as truncated. Default size: 2 KB per value **(assumed)**.
- **VAL-5** Values whose argument name, dictionary key or attribute name looks sensitive are replaced with `[REDACTED]` **before leaving the program**. Defaults include `password`, `secret`, `token`, `api_key` and `authorization`; users can add names.
- **VAL-6** The README states that name-based redaction cannot catch every secret, such as one inside a plain string or returned by a function like `get_token()`. Return values are not hidden based on the function name.

### 4.5 Collector process

- **COL-1** The collector is a separate process that shares no memory with the traced program. It starts and stops automatically.
- **COL-2** Data the collector has received survives an unhandled exception, `os._exit`, a segmentation fault or `kill -9` of the traced program.
- **COL-3** Each event is handed to the operating system as it happens, not queued for a background thread. A crash therefore loses no events except any already reported as dropped, and the function that crashed is recorded as `interrupted`.
- **COL-4** Pressing Ctrl+C in the terminal does not stop the collector before it has saved or finalised the run.
- **COL-5** If the collector fails to start, crashes or falls behind, the program continues. The program waits at most 250 ms for a collector that is behind; after that, calls are dropped instead, and the number dropped is reported.
- **COL-6** Memory use is capped, at 256 MB by default **(assumed)**. When the cap is reached, the oldest finished calls are removed and the count is reported.
- **COL-7** Without a database, the collector keeps the run in memory after the program ends so it can be viewed. It exits 30 minutes after the program ends, or earlier on `calltape stop`.
- **COL-8** The collector does not hold the program's output streams open, so `python app.py | less` ends when the program ends.
- **COL-9** The collector accepts connections only from the same user on the same machine.

### 4.6 SQLite storage

- **DB-1** `--db PATH` or `CALLTAPE_DB` streams events to a SQLite file during the run, not just at the end.
- **DB-2** Only the collector writes to the database. The traced program never does.
- **DB-3** One file can hold many runs and can be read while a run is in progress.
- **DB-4** After a crash of the traced program, the file is valid and contains every event the collector received.
- **DB-5** If writing fails, for example because the disk is full, the collector continues in memory and reports the error.
- **DB-6** The file stores a schema version. An incompatible file is refused with a clear message and is never modified.

### 4.7 Viewing and export

All commands read from running collectors, or from a file given with `--db`. They use the latest run unless a run ID is given.

| Command | Result |
|---|---|
| `calltape runs` | List of runs with start time, command, status and call count |
| `calltape show [RUN]` | Call tree with arguments, output and time |
| `calltape show --slowest N` | Functions ranked by total time, with call count and self time |
| `calltape show --errors` | Calls that raised or were interrupted, with their stacks |
| `calltape export [RUN] --output FILE` | The complete run as documented, versioned JSON |
| `calltape stop` | Stop idle collectors and discard their in-memory data |

- **VIEW-1** Any dropped, removed or truncated data is stated in the output, so an incomplete trace never looks complete.

## 5. Non-functional requirements

- **NFR-1 Transparency:** with tracing on, return values, exceptions and exit codes are unchanged. Errors inside calltape never reach the program.
- **NFR-2 Overhead:** the initial target is at most 20 µs per traced call with small arguments, and no measurable per-call cost for tagged functions when tracing is off. The prototype met both (section 12). Large arguments cost more, roughly in proportion to the number of values captured.
- **NFR-3 Dependencies:** no runtime dependencies outside the standard library.
- **NFR-4 Privacy:** calltape makes no network connections beyond the local machine and has no telemetry.
- **NFR-5 Compatibility:** Python 3.12 and later on macOS, Linux and Windows. Tests run on 3.15 only, and the README says so. 3.12 introduced `sys.monitoring`, which has lower overhead than older tracing interfaces and clearly distinguishes returns, yields and exceptions.

## 6. Packaging and release

- **PKG-1** Uses `pyproject.toml` and a `src/` layout, and publishes a pure-Python wheel and a source distribution.
- **PKG-2** The GitHub repository is public and contains a README, MIT licence, changelog and contribution guide.
- **PKG-3** GitHub Actions runs linting and tests on Python 3.15, on Ubuntu, macOS and Windows, for each pull request.
- **PKG-4** Version tags publish to PyPI through Trusted Publishing, so no API token is stored. Releases are tried on TestPyPI first.
- **PKG-5** Versions follow semantic versioning, starting at `0.1.0`.

## 7. Out of scope for the first version

- Python 3.11 or earlier
- Databases other than SQLite, and OpenTelemetry export
- A web viewer and a public Python query API
- Starting or stopping tracing from code while the program runs
- Production features such as sampling
- Line-by-line tracing, variable tracking and replay
- Collecting from several machines

## 8. Acceptance criteria

The first version is done when automated tests show that:

1. The wheel installs into a clean virtual environment, and both activation methods trace a sample program that never imports calltape.
2. `tagged` mode records only tagged calls; `all` mode records project functions and no standard library or installed package functions.
3. Arguments, output, stack and time are correct for normal, async, generator, threaded and exception-raising functions.
4. An argument changed inside a function is still recorded with its value on entry.
5. After `kill -9` and after a forced segmentation fault, earlier calls are available and the active call is `interrupted`. This holds both with and without SQLite.
6. Killing the collector mid-run does not change the program's output or exit code.
7. Sensitive values never appear in collector memory, the SQLite file or the JSON export when their names match the redaction list.
8. With tracing off, no collector process starts.

## 9. Main risks

| Risk | Response |
|---|---|
| `all` mode is too slow for call-heavy programs | Prototype and measure first; offer exclude patterns and `tagged` mode |
| The startup hook causes concern or breaks in a future Python release | Keep it minimal, disclose it, and test each new Python version. `calltape run` also relies on it, so it checks that the hook is active and explains the problem if not |
| Conflicts with debuggers, profilers or coverage tools | Test alongside common tools; warn and document conflicts |
| Secrets end up in trace files | Redact by default, create files readable only by the user, document the limits |
| The name is taken before the first release | Publish an early, working `0.1.0` soon |

## 10. Open decisions

None.

## 11. Suggested build order

1. **Done:** prototype tracing and the collector → overhead measured, data survives `kill -9` (section 12)
2. Modes, tagging and value capture → verify: criteria 2, 3, 4 and 7
3. CLI and environment activation → verify: criteria 1 and 8
4. SQLite, viewing and export → verify: criteria 5 and 6
5. Packaging, CI and TestPyPI → verify: clean install from TestPyPI, then release `0.1.0`

## 12. Prototype results

Measured on 2026-12-12 with Python 3.15.3 on an Apple M1 Pro. The prototype has since been replaced by the real package and its tests.

Two ways of sending events were compared. Overhead is the median of 5 runs of 100,000 calls, including delivery of all events.

| | Background thread, every 50 ms | Direct, at each event |
|---|---|---|
| Cost per traced call, small arguments | about 4.4 µs | about 6.2 µs |
| Cost per traced call, 10-item nested order | about 33 µs | about 33 µs |
| Completed calls lost, crash in a busy loop | 10% to 25% | none |
| Function that crashed is recorded | no, if it crashes immediately | yes |

**Decision:** send directly. It costs about 2 µs more per call and removes the data loss.

Also confirmed:

- Untraced functions in `tagged` mode, and tagged functions with tracing off, show no meaningful added cost.
- Call trees are correct for nested, async, generator and threaded calls.
- Arguments keep their value on entry, and redaction works without running user code.
- Freezing or killing the collector does not hang the program or change its exit code; events are counted as dropped.

Not covered by the prototype: running on Python 3.12 to 3.14 (only the syntax was checked), Linux, SQLite, the startup hook, child processes, and filling stack gaps in `tagged` mode (REC-2).
