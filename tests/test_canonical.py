import subprocess
import sys

import pytest

from app.canonical import CanonicalError, canonical, canonical_hash


def test_sorted_keys_no_whitespace():
    assert canonical({"b": 1, "a": [True, None, "x"]}) == b'{"a":[true,null,"x"],"b":1}'


def test_key_order_does_not_matter():
    assert canonical({"a": 1, "b": {"y": 2, "x": 3}}) == canonical({"b": {"x": 3, "y": 2}, "a": 1})


def test_unicode_kept_as_utf8():
    assert canonical({"t": "0–4 °C"}) == '{"t":"0–4 °C"}'.encode("utf-8")


def test_identical_bytes_across_processes():
    """Same object -> identical bytes in a fresh interpreter (no hash-seed / dict-order effects)."""
    obj = {"device_id": "lg-0007", "seq": 117, "temp_mC": 3125, "z": {"b": [1, 2], "a": None}}
    code = ("from app.canonical import canonical;"
            f"import sys; sys.stdout.buffer.write(canonical({obj!r}))")
    outs = {subprocess.run([sys.executable, "-c", code], capture_output=True, check=True,
                           env={"PYTHONHASHSEED": str(seed), "PYTHONPATH": "."}).stdout
            for seed in (0, 1, 2)}
    assert outs == {canonical(obj)}


def test_known_hash_is_stable():
    # Pinned value: if this changes, every stored hash and signature breaks.
    assert canonical_hash({"a": 1}) == \
        "015abd7f5cc57a2dd94b7590f04ad8084273905ee33ec5cebeae62276a97f862"


@pytest.mark.parametrize("bad", [
    {"temp": 3.125},
    [1, 2.0],
    {"nested": {"deep": [0.1]}},
    {1: "int key"},
    (1, 2),
    {"s": {1, 2}},
    {"b": b"bytes"},
])
def test_rejects_non_canonical_types(bad):
    with pytest.raises(CanonicalError):
        canonical(bad)
