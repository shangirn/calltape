# Changelog

Versions follow [semantic versioning](https://semver.org).

## Unreleased

- Windows support
- Fix: tracing started twice when Python read `calltape.pth` twice, as in some virtual environments on Windows
- Fix: the collector could crash, losing a recording in memory, if a program ended while a command was reading it
- Fix: a run could be missing from a `--db` file if several programs opened the file at the same moment

## 0.1.0 (2026-12-12)

First version.

- Trace all project functions, or only those marked with `@calltape.tag`
- Record arguments, call stack, output or exception, and time taken
- Turn tracing on with `calltape run` or `CALLTAPE_MODE`
- Keep calls in a separate process that survives a crash of the program, or save them in SQLite
- View runs with `calltape runs`, `show` and `export`
