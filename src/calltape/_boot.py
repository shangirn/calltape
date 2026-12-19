"""Startup hook. calltape.pth runs main() each time Python starts in this environment.

Keep this module tiny: it is loaded even when tracing is off.
"""

import os
import sys

started = False


def main():
    global started
    if os.environ.get("CALLTAPE_MODE", "off") in ("", "off"):
        return
    if len(sys.orig_argv) > 1 and os.path.basename(sys.orig_argv[1]) in ("calltape", "calltape.exe"):
        return  # the command line tool itself
    if started:  # Python can read calltape.pth twice, for example in a virtualenv on Windows
        return
    started = True
    try:
        from calltape import _config, _session

        options = _config.read(os.environ)
        if options:
            _session.start(**options)
    except Exception as e:
        try:
            os.write(2, f"calltape: running without tracing: {e}\n".encode())
        except OSError:
            pass
