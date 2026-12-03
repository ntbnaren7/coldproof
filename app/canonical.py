"""Canonical JSON encoding + hashing (HANDOFF 8.1). The one encoder used for everything hashed or signed.

Only dict (str keys) / list / str / int / bool / None are allowed. Floats are rejected so money,
temperatures and coordinates are always integers and the bytes are identical across runs/machines.
"""

import hashlib
import json
from typing import Any


class CanonicalError(TypeError):
    pass


def _check(obj: Any, path: str) -> None:
    if obj is None or isinstance(obj, (str, bool, int)):
        return
    if isinstance(obj, float):
        raise CanonicalError(f"float not allowed at {path}: use integer units")
    if isinstance(obj, list):
        for i, v in enumerate(obj):
            _check(v, f"{path}[{i}]")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise CanonicalError(f"non-string key {k!r} at {path}")
            _check(v, f"{path}.{k}")
        return
    raise CanonicalError(f"type {type(obj).__name__} not allowed at {path}")


def canonical(obj: Any) -> bytes:
    _check(obj, "$")
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as e:   # e.g. a lone surrogate accepted by json.loads
        raise CanonicalError(f"string is not valid UTF-8: {e.reason}") from e


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_hash(obj: Any) -> str:
    return sha256_hex(canonical(obj))
