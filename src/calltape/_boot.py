"""Startup hook. calltape.pth runs main() each time Python starts in this environment.

Keep this module tiny: it is loaded even when tracing is off.
"""

import os
import sys


def main():
    if os.environ.get("CALLTAPE_MODE", "off") in ("", "off"):
        return
    if len(sys.orig_argv) > 1 and os.path.basename(sys.orig_argv[1]) == "calltape":
        return  # the command line tool itself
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
