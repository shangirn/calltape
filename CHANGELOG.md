# Changelog

Versions follow [semantic versioning](https://semver.org).

## 0.1.0 (2026-12-12)

First version.

- Trace all project functions, or only those marked with `@calltape.tag`
- Record arguments, call stack, output or exception, and time taken
- Turn tracing on with `calltape run` or `CALLTAPE_MODE`
- Keep calls in a separate process that survives a crash of the program, or save them in SQLite
- View runs with `calltape runs`, `show` and `export`
