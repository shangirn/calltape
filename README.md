# calltape

Record what a Python program's functions do while it runs: arguments, call stack, output and time taken. No code changes needed, and the recording survives a crash.

```console
$ calltape run shop.py
$ calltape show
Run 20261212-220256-674baa: finished, 9 calls, 1 process, 34.1 ms
Command: python shop.py

__main__.checkout(order_id=1, items=[(1, 9.5), (1, 10)]) -> {'paid': 19.5}  115 µs
  __main__.price(items=[(1, 9.5), (1, 10)]) -> 19.5  19.2 µs
  __main__.charge(order_id=1, amount=19.5, api_key=[REDACTED]) -> {'paid': 19.5}  4.88 µs
...
```

calltape is made for development and debugging, not for production.

## Install

```bash
pip install calltape
```

Install it in the virtual environment that runs your program. It has no dependencies.

It works on macOS, Linux and Windows. It is written for Python 3.12 and later, but **tested on Python 3.15 only**.

## Record

```bash
calltape run app.py --port 8000        # a script
calltape run -m mypackage              # a module
CALLTAPE_MODE=all python app.py        # the same, through the environment
```

By default, every function in files under the current directory is traced. The standard library and installed packages are not.

To trace only some functions, tag them and use `tagged` mode:

```python
import calltape

@calltape.tag
def charge(order_id, amount):
    ...
```

```bash
calltape run --mode tagged app.py
```

The tag returns your function unchanged, so it costs nothing when tracing is off.

| Option | Variable | Meaning |
|---|---|---|
| `--mode` | `CALLTAPE_MODE` | `all`, `tagged` or `off` |
| `--db FILE` | `CALLTAPE_DB` | Save the calls in this SQLite file |
| `--root DIR` | `CALLTAPE_ROOT` | Project folder (default: the current directory) |
| `--include MODULE` | `CALLTAPE_INCLUDE` | Also trace this module, for example `requests` |
| `--exclude MODULE` | `CALLTAPE_EXCLUDE` | Do not trace this module |
| `--redact NAME` | `CALLTAPE_REDACT` | Also hide values with this name |
| `--max-value N` | `CALLTAPE_MAX_VALUE` | Characters kept per value (default: 2048) |
| `--max-memory SIZE` | `CALLTAPE_MAX_MEMORY` | Memory for recorded calls (default: `256MB`) |

Repeat an option to give several modules or names. In a variable, separate them with commas.

## View

| Command | Result |
|---|---|
| `calltape runs` | List of runs |
| `calltape show [RUN]` | Call tree of the latest run, or of the one given |
| `calltape show --errors` | Where each error began, and the calls that led there |
| `calltape show --slowest 10` | The slowest functions |
| `calltape export --output run.json` | The whole run as JSON |
| `calltape stop` | Discard finished runs that are in memory |

Without `--db`, a run stays in memory for 30 minutes after the program ends. For a run saved in a file, add `--db FILE` to these commands.

## If the program crashes

A separate process holds the recording. Each event is handed to the operating system as it happens, so calls are kept even after `kill -9` or a segmentation fault. The function that crashed is shown as `INTERRUPTED`, with its arguments.

If that process falls behind, your program waits for it very briefly (250 ms at most). After that, whole calls are dropped, and the views say how many.

## Privacy

Recordings contain your program's data. Treat them like logs that may hold secrets.

- Values whose argument, key or attribute name contains `password`, `passwd`, `secret`, `token`, `api_key`, `apikey` or `authorization` are replaced with `[REDACTED]` before they leave your program.
- **This does not catch every secret.** A secret inside an ordinary string is recorded, and so is the value returned by a function like `get_token()`.
- Files and memory are readable only by your user. Nothing is sent over the network.
- On Windows, a `--db` file gets the permissions of its folder, so keep it in a folder that only you can read.

## What gets installed

calltape installs a startup hook, `calltape.pth`, which Python runs each time it starts in that environment. This makes `CALLTAPE_MODE` work without code changes. When tracing is off, the hook only checks that variable, which takes about 0.2 ms. Uninstalling calltape removes it.

## Cost

Measured on an Apple M1 Pro: about 7 µs per traced call with small arguments, more with large ones, and 13 ms at startup. A run of a million small calls takes about 83 MB on disk.

## Known limits

- Functions written in C and code given with `python -c` are not traced.
- While tracing is on, a project file named like one of the standard modules that calltape loads first, such as `signal.py` or `types.py`, is ignored in favour of Python's own.
- NumPy arrays and pandas objects show little more than their type.
- If the program is killed while the recording is behind, the last dropped calls cannot be counted. The views warn that the latest calls may be missing.
- On Windows, `calltape run` starts the program as a child process instead of becoming it, so stopping `calltape` itself, for example with Task Manager, does not stop the program.

## More

[Requirements](https://github.com/shangirn/calltape/blob/main/docs/REQUIREMENTS.md) · [Design](https://github.com/shangirn/calltape/blob/main/docs/IMPLEMENTATION.md) · [Contributing](https://github.com/shangirn/calltape/blob/main/CONTRIBUTING.md) · [Changelog](https://github.com/shangirn/calltape/blob/main/CHANGELOG.md) · [MIT licence](https://github.com/shangirn/calltape/blob/main/LICENSE)
