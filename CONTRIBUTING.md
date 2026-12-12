# Contributing

You need Python 3.15 on macOS or Linux, and pip 25.1 or later.

```bash
python3.15 -m venv .venv
.venv/bin/python -m pip install -e . --group dev
.venv/bin/python -m pytest
.venv/bin/ruff check
```

- [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) says what calltape must do, and [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md) how it does it. Update them when a change affects them.
- Add a test for every fix and feature. Most tests run a small program with calltape and check what was recorded.
- Tracing must never change what the traced program does, and capturing a value must never run the program's code.
- Use only the standard library in the package, and avoid features newer than Python 3.12.

## Releasing

1. Set `__version__` in `src/calltape/__init__.py` and the date in `CHANGELOG.md`. For the first release, also change the install command in `README.md` to `pip install calltape`.
2. Push a tag such as `v0.1.0`. GitHub Actions tests it, publishes it to TestPyPI, then to PyPI.

This uses [trusted publishing](https://docs.pypi.org/trusted-publishers/), so there is no token to store. It needs a one-time setup on both [PyPI](https://pypi.org/manage/account/publishing/) and [TestPyPI](https://test.pypi.org/manage/account/publishing/): project `calltape`, owner `shangirn`, repository `calltape`, workflow `release.yml`, and environment `pypi` or `testpypi`.
