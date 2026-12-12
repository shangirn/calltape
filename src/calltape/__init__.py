"""Record the arguments, call stack, output and timing of Python function calls."""

__version__ = "0.1.0"
__all__ = ["tag"]

_active = None  # the running Tracer, if any


def tag(fn):
    """Mark a function to be traced in ``tagged`` mode. Returns ``fn`` itself."""
    inner = fn
    while (wrapped := getattr(inner, "__wrapped__", None)) is not None:
        inner = wrapped  # the user's function, not the wrapper another decorator put around it
    code = getattr(inner, "__code__", None)
    if code is None:
        raise TypeError(f"calltape.tag expects a function, got {type(fn).__name__}")
    if _active is not None:
        _active.tag(code)
    return fn
