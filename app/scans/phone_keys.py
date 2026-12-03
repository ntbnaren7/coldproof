"""Phone keys (G4, G13): WebCrypto ECDSA P-256, private key non-extractable on the phone.

The browser exports only the public key as a JWK. Signatures from WebCrypto are raw r||s
(IEEE P1363, 64 bytes), converted here to DER for `cryptography`.
"""

import base64
import hashlib
import json
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature


class BadKey(ValueError):
    pass


def _b64url(s: str) -> bytes:
    if not isinstance(s, str) or len(s) > 100:
        raise BadKey("bad base64url field")
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except (ValueError, TypeError) as e:
        raise BadKey("bad base64url field") from e


def load_jwk(jwk: Any) -> ec.EllipticCurvePublicKey:
    """Public P-256 JWK only. A JWK carrying a private part ('d') is refused outright."""
    if not isinstance(jwk, dict):
        raise BadKey("public key must be a JWK object")
    if "d" in jwk:
        raise BadKey("that is a PRIVATE key; only the public key may leave the phone")
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise BadKey("phone key must be ECDSA P-256")
    x, y = _b64url(jwk.get("x", "")), _b64url(jwk.get("y", ""))
    if len(x) != 32 or len(y) != 32:
        raise BadKey("bad P-256 coordinates")
    try:
        return ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                             ec.SECP256R1()).public_key()
    except ValueError as e:
        raise BadKey("point is not on the curve") from e


def public_jwk(jwk: dict) -> dict:
    """The stored form: only the public members."""
    return {"kty": "EC", "crv": "P-256", "x": jwk["x"], "y": jwk["y"]}


def thumbprint(jwk: dict) -> str:
    """RFC 7638 JWK thumbprint (SHA-256, base64url): one row per physical key."""
    canon = json.dumps({"crv": "P-256", "kty": "EC", "x": jwk["x"], "y": jwk["y"]},
                       separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(hashlib.sha256(canon.encode()).digest()).rstrip(b"=").decode()


def verify_p1363(key: ec.EllipticCurvePublicKey, data: bytes, sig_b64: str) -> bool:
    try:
        raw = base64.b64decode(sig_b64, validate=True)
    except (ValueError, TypeError):
        return False
    if len(raw) != 64:
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        key.verify(der, data, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False
