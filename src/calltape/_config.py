"""Settings. The environment is the only source; `calltape run` sets it from its options."""

import os
import re

MODES = ("all", "tagged", "off")
APPLICATION_ID = 0x63746170  # "ctap", marks a SQLite file as ours
SCHEMA_VERSION = 1
UNITS = {"KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30}


def read(env):
    """Return the options for `_session.start()`, or None if tracing is off."""
    mode = env.get("CALLTAPE_MODE") or "off"
    if mode not in MODES:
        raise ValueError(f"CALLTAPE_MODE must be one of {', '.join(MODES)}, not {mode!r}")
    root = os.path.abspath(env.get("CALLTAPE_ROOT") or ".")
    if not os.path.isdir(root):
        raise ValueError(f"CALLTAPE_ROOT is not a directory: {root}")
    database = env.get("CALLTAPE_DB") or None
    if database:
        database = os.path.abspath(database)
        check_database(database)
        folder = os.path.dirname(database)
        if not os.access(database if os.path.exists(database) else folder, os.W_OK):
            raise ValueError(f"cannot write to {database}")
    options = {
        "mode": mode,
        "root": root,
        "db": database,
        "include": words(env, "CALLTAPE_INCLUDE"),
        "exclude": words(env, "CALLTAPE_EXCLUDE"),
        "redact": words(env, "CALLTAPE_REDACT"),
        "max_value": number(env, "CALLTAPE_MAX_VALUE", "2048"),
        "max_memory": size(env, "CALLTAPE_MAX_MEMORY", "256MB"),
        "linger": number(env, "CALLTAPE_LINGER", "1800"),  # internal, for the tests
    }
    return None if mode == "off" else options


def check_database(path):
    """Refuse a file that is not ours. Reads the SQLite header only, so nothing is changed."""
    if not os.path.exists(path):
        return
    if not os.path.isfile(path):
        raise ValueError(f"{path} is not a file")
    with open(path, "rb") as f:
        head = f.read(100)
    if not head:
        return  # an empty file, as made by mktemp
    if head[:16] != b"SQLite format 3\0" or int.from_bytes(head[68:72]) != APPLICATION_ID:
        raise ValueError(f"{path} is not a calltape file")
    version = int.from_bytes(head[60:64])
    if version != SCHEMA_VERSION:
        raise ValueError(f"{path} was made by another version of calltape (format {version}, not {SCHEMA_VERSION})")


def words(env, name):
    return [w.strip() for w in env.get(name, "").split(",") if w.strip()]


def number(env, name, default):
    text = env.get(name) or default
    if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) == 0:
        raise ValueError(f"{name} must be a positive whole number, not {text!r}")
    return int(text)


def size(env, name, default):
    text = env.get(name) or default
    match = re.fullmatch(r"([0-9]{1,9}) ?(KB|MB|GB)", text.upper())
    if not match or int(match[1]) * UNITS[match[2]] < UNITS["MB"]:
        raise ValueError(f"{name} must be at least 1MB, written like 256MB or 1GB, not {text!r}")
    return int(match[1]) * UNITS[match[2]]
