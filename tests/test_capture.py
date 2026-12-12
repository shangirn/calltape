import enum
import io
import json
from collections import OrderedDict, defaultdict, namedtuple
from dataclasses import dataclass

import pytest

from calltape._capture import REDACTED, Capture

cap = Capture()
Point = namedtuple("Point", "x y")


class Colour(enum.StrEnum):
    RED = "red"


@dataclass
class User:
    name: str
    password: str


def T(cls):
    return f"{__name__}.{cls.__qualname__}"


@pytest.mark.parametrize("value, expected", [
    (None, None), (True, True), (3, 3), (1.5, 1.5), ("hi", "hi"),
    ([1, [2]], [1, [2]]), ({"a": 1}, {"a": 1}), ({}, {}),
    ((1, 2), {"$type": "tuple", "$value": [1, 2]}),
    ({1}, {"$type": "set", "$value": [1]}),
    (b"ab", {"$type": "bytes", "$value": "b'ab'"}),
    (float("inf"), {"$type": "float", "$value": "inf"}),
    (2**70, {"$type": "int", "$value": str(2**70)}),
    pytest.param(10**5000, {"$type": "int", "$truncated": True}, id="huge-int"),
    ({1: "a"}, {"$type": "dict", "$value": [[1, "a"]]}),
    ({"$type": "fake"}, {"$type": "dict", "$value": [["$type", "fake"]]}),
    (Point(1, 2), {"$type": T(Point), "$value": {"$type": "tuple", "$value": [1, 2]}}),
    (OrderedDict(a=1), {"$type": "collections.OrderedDict", "$value": {"a": 1}}),
    (defaultdict(list, a=[1]), {"$type": "collections.defaultdict", "$value": {"a": [1]}}),
    (User("jo", "x"), {"$type": T(User), "$attrs": {"name": "jo", "password": REDACTED}}),
    (User, {"$type": "type", "$name": T(User)}),
    (T, {"$type": "function", "$name": "T"}),
    (len, {"$type": "builtin_function_or_method", "$name": "len"}),
    (json, {"$type": "module", "$name": "json"}),
    (ValueError("bad", 1), {"$type": "ValueError", "$args": ["bad", 1]}),
])
def test_values(value, expected):
    assert cap.value(value) == expected


def test_str_enum_keeps_its_value():
    assert cap.value(Colour.RED)["$value"] == "red"


def test_slots():
    class Base:
        __slots__ = ("a", "unset")

    class Child(Base):
        __slots__ = ("token",)

    c = Child()
    c.a, c.token = 1, "x"
    assert cap.value(c)["$attrs"] == {"a": 1, "token": REDACTED}


@pytest.mark.parametrize("key", ["password", "DB_PASSWORD", "x-api-key", "Authorization", b"secret", Colour.RED])
def test_redacts_keys_at_any_depth(key):
    out = json.dumps(Capture(redact=["red"]).value([{"a": {key: "hunter2"}}]))
    assert "hunter2" not in out and REDACTED in out


def test_redacts_arguments():
    assert cap.argument("user_token", "hunter2") == REDACTED


def test_long_text_is_cut():
    out = cap.value("x" * 5000)
    assert out == {"$type": "str", "$value": "x" * 2048, "$truncated": True}


@pytest.mark.parametrize("value", [
    list(range(10**6)), {i: i for i in range(10**5)}, ["x" * 1000] * 40, [[["y" * 99] * 50] * 50] * 50,
    type("Big", (list,), {})(range(10**6)), {"k" * 5000: 1},
])
def test_size_is_bounded(value):
    out = json.dumps(cap.value(value))
    assert "$truncated" in out
    assert len(out) < 4 * 2048


def test_self_reference():
    loop = []
    loop.append(loop)
    assert "$truncated" in json.dumps(cap.value(loop))


def test_hostile_objects_run_no_code():
    ran = []

    def trap(*args, **kw):
        ran.append(1)
        raise RuntimeError

    names = ["__repr__", "__str__", "__getattribute__", "__getattr__", "__iter__", "__len__", "__getitem__",
             "__eq__", "__hash__", "__bool__", "__int__", "__index__", "__float__", "__format__", "__pos__",
             "__bytes__", "__contains__", "items", "keys", "__class_getitem__", "__copy__"]
    Meta = type("Meta", (type,), {n: trap for n in names} | {"mro": type.mro})
    for base in (object, dict, list, tuple, str, int, float, bytes, set, Exception):
        body = {n: trap for n in names} | {"prop": property(trap)}
        for extra in ({}, {"__dict__": property(trap)}, {"__slots__": ()}):
            cls = Meta("Evil", (base,), body | extra)
            value = base.__new__(cls)
            ran.clear()
            out = cap.value([value, {"k": value}, cls])
            assert not ran, (base, extra)
            assert "$error" not in out
            json.dumps(out)


def test_does_not_consume():
    gen = (i for i in range(3))
    it = iter([1, 2])
    f = io.StringIO("text")
    cap.value([gen, it, f])
    assert list(gen) == [0, 1, 2] and list(it) == [1, 2] and f.read() == "text"


def test_failure_is_contained(monkeypatch):
    monkeypatch.setattr(cap, "_walk", json.loads)  # fails with this many arguments
    assert cap.value(1) == {"$error": "TypeError"}
