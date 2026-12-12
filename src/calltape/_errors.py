"""Tell calltape's own errors from the program's.

A signal handler can run, and raise, at any moment: also while a call is being recorded.
Such an exception belongs to the program, for example a timeout, and must reach it.
"""

import os

PACKAGE = os.path.dirname(__file__) + os.sep
STDLIB = os.path.dirname(os.__file__) + os.sep


def is_from_program(exc):
    if not isinstance(exc, Exception):
        return True  # such as KeyboardInterrupt
    tb = exc.__traceback__
    while tb is not None:
        file = tb.tb_frame.f_code.co_filename
        ours = file.startswith((PACKAGE, STDLIB, "<frozen ")) and "site-packages" not in file.removeprefix(PACKAGE)
        if not ours:
            return True
        tb = tb.tb_next
    return False
