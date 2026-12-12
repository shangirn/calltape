"""Turn live values into JSON-ready data without running any user code.

Subclasses can override their methods, so values are only touched through exact
built-in types or through the methods of the built-in base class.
"""

import types
from functools import lru_cache
from itertools import islice

from calltape._errors import is_from_program

MAX_DEPTH = 4
MAX_ITEMS = 50
MAX_KEY = 100
MAX_TRACEBACK = 20
REDACTED = "[REDACTED]"
SENSITIVE = ("password", "passwd", "secret", "token", "api_key", "apikey", "authorization")

# `cls in mro` would compare with ==, which a metaclass can override.
_is_subclass = type.__subclasscheck__  # (base, cls)
_mro = type.__dict__["__mro__"].__get__
_vars = type.__dict__["__dict__"].__get__
_module = type.__dict__["__module__"].__get__
_qualname = type.__dict__["__qualname__"].__get__
_exc_args = BaseException.args.__get__
_exc_traceback = BaseException.__traceback__.__get__


def type_name(t):
    module = _module(t)
    if type(module) is not str or module == "builtins":
        return _qualname(t)
    return f"{module}.{_qualname(t)}"


class Capture:
    def __init__(self, max_value=2048, redact=()):
        self.max_value = max_value
        words = tuple(_normal(w) for w in (*SENSITIVE, *redact))
        self.is_sensitive = lru_cache(4096)(lambda name: any(w in _normal(name) for w in words))

    def value(self, v):
        try:
            return self._walk(v, 0, [self.max_value])
        except Exception as e:  # e.g. another thread changed a dict while it was read
            if is_from_program(e):
                raise
            return {"$error": type_name(type(e))}

    def argument(self, name, v):
        return REDACTED if self.is_sensitive(name) else self.value(v)

    def exception(self, exc):
        out = self.value(exc)
        frames, tb = [], _exc_traceback(exc)
        while tb is not None:
            code = tb.tb_frame.f_code
            frames.append([code.co_filename, tb.tb_lineno, code.co_qualname])
            tb = tb.tb_next
        out["$traceback"] = frames[-MAX_TRACEBACK:]
        return out

    def _walk(self, v, depth, budget):
        """`budget` is a one-item list: the characters this value may still use."""
        t = type(v)
        if v is None or t is bool:
            budget[0] -= 4
            return v
        if t is int:
            budget[0] -= 8
            if -(2**63) <= v < 2**63:
                return v
            if v.bit_length() <= 1024:
                return {"$type": "int", "$value": str(v)}
            return {"$type": "int", "$truncated": True}
        if t is float:
            budget[0] -= 8
            return v if v - v == 0 else {"$type": "float", "$value": repr(v)}
        if t is str:
            room = max(budget[0], 0)
            budget[0] -= len(v)
            return v if len(v) <= room else {"$type": "str", "$value": v[:room], "$truncated": True}
        if t is bytes or t is bytearray:
            room = max(budget[0], 0)
            budget[0] -= len(v)
            out = {"$type": t.__name__, "$value": repr(bytes(v[:room]))}
            return out if len(v) <= room else out | {"$truncated": True}
        if t is list or t is tuple or t is set or t is frozenset:
            items, cut = self._items(v, depth, budget)
            if t is list and not cut:
                return items
            out = {"$type": t.__name__, "$value": items}
            return out | {"$truncated": True} if cut else out
        if t is dict:
            pairs, plain, cut = self._pairs(v, depth, budget)
            if plain and not cut:
                return dict(pairs)
            out = {"$type": "dict", "$value": dict(pairs) if plain else pairs}
            return out | {"$truncated": True} if cut else out
        return self._object(v, t, depth, budget)

    def _items(self, v, depth, budget):
        if depth >= MAX_DEPTH:
            return [], len(v) > 0
        out = []
        for x in islice(v, MAX_ITEMS):
            if budget[0] <= 0:
                break
            out.append(self._walk(x, depth + 1, budget))
        return out, len(out) < len(v)

    def _pairs(self, d, depth, budget):
        """Return ([[key, value], ...], all keys are plain text?, truncated?)."""
        if depth >= MAX_DEPTH:
            return [], True, len(d) > 0
        out, plain = [], True
        for k, x in list(islice(d.items(), MAX_ITEMS)):
            if budget[0] <= 0:
                break
            name = _text(k)
            if type(k) is str and len(k) <= MAX_KEY and not k.startswith("$"):
                budget[0] -= len(k)
            else:
                plain = False
                k = self._walk(k, depth + 1, budget)
            hide = name is not None and self.is_sensitive(name[:MAX_KEY])
            out.append([k, REDACTED if hide else self._walk(x, depth + 1, budget)])
        return out, plain, len(out) < len(d)

    def _object(self, v, t, depth, budget):
        name = type_name(t)
        budget[0] -= len(name)
        out = {"$type": name}
        if _is_subclass(type, t):
            return out | {"$name": type_name(v)}
        if t is types.FunctionType:
            return out | {"$name": v.__code__.co_qualname}
        if t is types.MethodType:
            fn = v.__func__
            return out | {"$name": fn.__code__.co_qualname} if type(fn) is types.FunctionType else out
        if t is types.BuiltinFunctionType:
            return out | {"$name": v.__qualname__}
        if _is_subclass(types.ModuleType, t):
            module_name = types.ModuleType.__dict__["__dict__"].__get__(v).get("__name__")
            return out | {"$name": module_name} if type(module_name) is str else out

        for base, plain in _PLAIN:
            if _is_subclass(base, t):
                out["$value"] = self._walk(plain(v), depth, budget)
                break
        if _is_subclass(BaseException, t):
            out["$args"] = self._items(_exc_args(v), depth, budget)[0]
        attrs = _attributes(v, t)
        if attrs:
            pairs, plain, cut = self._pairs(attrs, depth, budget)
            out["$attrs"] = dict(pairs) if plain else pairs
            if cut:
                out["$truncated"] = True
        return out


# Built-in bases, with a way to copy a subclass instance into the plain type.
# Containers are cut before copying, so a huge one stays cheap.
_PLAIN = (
    (str, str.__str__),
    (int, int.__pos__),
    (float, float.__pos__),
    (bytes, lambda v: bytes.__getitem__(v, slice(None))),
    (dict, lambda v: dict(islice(dict.items(v), MAX_ITEMS + 1))),
    (list, lambda v: list(islice(list.__iter__(v), MAX_ITEMS + 1))),
    (tuple, lambda v: tuple(islice(tuple.__iter__(v), MAX_ITEMS + 1))),
)


def _normal(name):
    return name.lower().replace("-", "_")


def _text(key):
    """The text of a dictionary key, for redaction, or None."""
    t = type(key)
    if t is str:
        return key
    if t is bytes:
        return key.decode("latin-1")
    return str.__str__(key) if _is_subclass(str, t) else None


def _attributes(v, t):
    """Read instance attributes from storage, never through properties."""
    out = {}
    dict_found = False
    for cls in _mro(t):
        members = _vars(cls)
        if not dict_found and "__dict__" in members:
            dict_found = True
            slot = members["__dict__"]
            if type(slot) is types.GetSetDescriptorType:
                out.update(islice(dict.items(slot.__get__(v)), MAX_ITEMS + 1))
        if "__slots__" in members:
            for name, member in list(members.items()):
                if type(member) is types.MemberDescriptorType:
                    try:
                        out[name] = member.__get__(v)
                    except AttributeError:
                        pass  # slot not set
    return out
