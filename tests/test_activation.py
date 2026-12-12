import json
import os
import signal
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from calltape import _config

REPO = Path(__file__).parent.parent
APP = "import sys\ndef f(x): return x\nprint(f(sys.argv[1:]))\n"


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    """A new environment with only the built wheel installed. Returns its bin folder."""
    folder = tmp_path_factory.mktemp("clean")
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check", "-q"]
    subprocess.run([*pip, "wheel", REPO, "--no-deps", "--no-build-isolation", "-w", folder], check=True)
    venv.create(folder / "env", with_pip=False)
    (wheel,) = folder.glob("*.whl")
    subprocess.run([*pip, "--python", folder / "env/bin/python", "install", "--no-index", wheel], check=True)
    return folder / "env/bin"


def finish(p):
    out, err = p.communicate(timeout=30)
    return p.returncode, out, err


def test_wheel_traces_an_untouched_program_both_ways(program, clean):
    program.write(APP)
    app = program.project / "app.py"
    p = program.popen([clean / "calltape", "run", app, "--port", "8000"], env=program.env(), cwd=program.project)
    assert finish(p) == (0, "['--port', '8000']\n", "")
    assert program.trace().names == ["f"]

    p = program.popen([clean / "python", "app.py", "x"], env=program.env(CALLTAPE_MODE="all"), cwd=program.project)
    assert finish(p) == (0, "['x']\n", "")
    t = program.trace()
    assert t.names == ["f", "f"]


@pytest.mark.parametrize("mode", [None, "", "off"])
def test_off_starts_nothing(program, mode):
    program.write(APP + "import os; print('calltape._session' in sys.modules)\n")
    env = program.env() if mode is None else program.env(CALLTAPE_MODE=mode)
    assert finish(program.popen([sys.executable, program.project / "app.py"], env=env)) == (0, "[]\nFalse\n", "")
    assert not program.collectors()
    assert not os.path.exists(program.socket)


INSPECT = """
    import json, os, signal, sys, threading
    def f(): return 1
    f()
    print(json.dumps({
        "argv": sys.argv, "path": sys.path, "name": __name__, "file": __file__, "cwd": os.getcwd(),
        "flags": str(sys.flags), "prefix": sys.prefix, "executable": sys.executable,
        "stdin": sys.stdin.read(), "threads": threading.active_count(),
        "sigint": str(signal.getsignal(signal.SIGINT)), "main": sorted(vars(sys.modules["__main__"])),
    }))
    print("error", file=sys.stderr)
    sys.exit(3)
    """


@pytest.mark.parametrize("target", [["app.py"], ["-m", "app"]])
def test_program_sees_the_same_world(program, target):
    program.write(INSPECT)
    args = [*target, "--mode", "x y", "-m", "--", "--root=z"]

    def result(command):
        p = program.popen([*command, *args], env=program.env(), cwd=program.project)
        out, err = p.communicate("input", timeout=30)
        return p.returncode, json.loads(out), err

    plain = result([sys.executable])
    traced = result([Path(sys.executable).with_name("calltape"), "run"])
    assert plain == traced
    assert plain[0] == 3
    assert program.trace().names == ["f"]


def test_signal_ends_the_program_directly(program):
    program.write("import time\nprint('ready', flush=True)\ntime.sleep(60)")
    p = program.start()
    p.stdout.readline()
    p.send_signal(signal.SIGTERM)
    assert finish(p)[0] == -signal.SIGTERM


def test_options_override_the_environment(program):
    program.write("import calltape\n@calltape.tag\ndef a(): pass\ndef b(): pass\na(); b()")
    run = [Path(sys.executable).with_name("calltape"), "run"]
    app = program.project / "app.py"
    env = program.env(CALLTAPE_MODE="tagged", CALLTAPE_ROOT="/nowhere")
    assert finish(program.popen([*run, f"--root={program.project}", "--mode", "all", app], env=env)) == (0, "", "")
    assert program.trace().names == ["a", "b"]
    assert finish(program.popen([*run, "--root", program.project, app], env=env)) == (0, "", "")
    assert program.trace().names == ["a", "b", "a"]


@pytest.mark.parametrize("variable, value", [
    ("MODE", "everything"), ("ROOT", "/nowhere"), ("MAX_VALUE", "-1"), ("MAX_VALUE", "many"),
    ("MAX_MEMORY", "256"), ("MAX_MEMORY", "1KB"),
])
def test_invalid_settings(program, variable, value):
    program.write(APP)
    app = program.project / "app.py"
    env = program.env(**{"CALLTAPE_MODE": "all", f"CALLTAPE_{variable}": value})
    code, out, err = finish(program.popen([sys.executable, app], env=env))
    assert (code, out) == (0, "[]\n")
    assert err.startswith("calltape: running without tracing: ") and err.count("\n") == 1
    code, out, err = finish(program.popen([Path(sys.executable).with_name("calltape"), "run", app], env=env))
    assert (code, out) == (2, "")
    assert f"CALLTAPE_{variable}" in err


def test_sizes():
    def read(text):
        return _config.read({"CALLTAPE_MODE": "all", "CALLTAPE_MAX_MEMORY": text})["max_memory"]
    assert (read("2GB"), read("5 mb"), read("2048kb")) == (2 << 30, 5 << 20, 2 << 20)


@pytest.mark.parametrize("args", [["run"], ["run", "-m"], ["run", "--mode"], ["run", "--mode", "all"], [], ["nope"]])
def test_usage_errors(args):
    p = subprocess.run([Path(sys.executable).with_name("calltape"), *args], capture_output=True, text=True)
    assert p.returncode == 2
    assert "usage: calltape" in p.stderr and "Traceback" not in p.stderr


def test_inactive_hook_is_explained(program):
    program.write(APP)
    code = "import sys; sys.path[:0] = sys.argv.pop(1).split(':'); from calltape.cli import main; main()"
    p = program.popen([sys.executable, "-S", "-c", code, str(REPO / "src"), "run", program.project / "app.py"],
                      env=program.env())
    status, out, err = finish(p)
    assert (status, out) == (2, "")
    assert "startup hook is not active" in err


def test_the_command_itself_is_not_traced(program):
    p = program.popen([Path(sys.executable).with_name("calltape"), "--version"],
                      env=program.env(CALLTAPE_MODE="nonsense"))
    code, out, err = finish(p)
    assert (code, err) == (0, "") and out.startswith("calltape ")


def test_child_processes_join_the_run(program):
    program.write("""
        import multiprocessing as mp, os, subprocess, sys
        import helper
        if __name__ == "__main__":
            with mp.get_context("spawn").Pool(2) as pool:
                print(pool.map(helper.square, [1, 2, 3]))
            subprocess.run([sys.executable, os.path.abspath("child.py")], cwd="/", check=True)
            helper.square(4)
        """, files={"helper.py": "def square(n): return n * n",
                    "child.py": "def in_child(): return 1\nin_child()"})
    app = program.project / "app.py"
    p = program.popen([sys.executable, app], env=program.env(CALLTAPE_MODE="all"), cwd=program.project)
    assert finish(p) == (0, "[1, 4, 9]\n", "")
    t = program.trace()
    assert sorted(c.args["n"] for c in t.all("square")) == [1, 2, 3, 4]
    assert t.one("in_child").process != t.all("square")[-1].process


def test_project_modules_with_common_names_still_win(program):
    program.write("import resource, queue, calendar\nprint(resource.mine, queue.mine, calendar.mine)",
                  files={f"{n}.py": "mine = 1" for n in ("resource", "queue", "calendar")})
    p = program.run()
    assert (p.stdout, p.stderr) == ("1 1 1\n", "")
