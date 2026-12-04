"""ECDSA P-256 + SHA-256 signatures (HANDOFF 8.2-8.3).

Signatures are DER-encoded, then base64. Private keys live only on the device (logger script /
phone); the server only ever loads public keys (rule 16).
"""

import base64
import hashlib
import binascii
import functools

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

_ALGO = ec.ECDSA(hashes.SHA256())


class InvalidKey(ValueError):
    pass


def generate_private_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def private_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def public_pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def public_key_pem(key: ec.EllipticCurvePublicKey) -> str:
    """Normalised PEM for a public key (what the server stores)."""
    return key.public_bytes(serialization.Encoding.PEM,
                            serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def load_private(pem: bytes) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise InvalidKey("private key must be ECDSA P-256")
    return key


def load_public(pem: str) -> ec.EllipticCurvePublicKey:
    """Parse and validate a public key: must be P-256. Raises InvalidKey otherwise."""
    try:
        key = serialization.load_pem_public_key(pem.encode())
    except (ValueError, TypeError) as e:
        raise InvalidKey(f"not a PEM public key: {e}") from e
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise InvalidKey("public key must be ECDSA P-256")
    return key


def sign(key: ec.EllipticCurvePrivateKey, data: bytes) -> str:
    return base64.b64encode(key.sign(data, _ALGO)).decode()


@functools.lru_cache(maxsize=50_000)
def verify_pem_cached(public_pem_str: str, data: bytes, sig_b64: str) -> bool:
    """Same as verify() for a PEM key; memoised so re-verifying stored evidence on every page
    view costs one check per record per process. Pure: the inputs fully determine the answer."""
    return verify(load_public(public_pem_str), data, sig_b64)


def verify(public: ec.EllipticCurvePublicKey | str, data: bytes, sig_b64: str) -> bool:
    if isinstance(public, str):
        public = load_public(public)
    try:
        public.verify(base64.b64decode(sig_b64, validate=True), data, _ALGO)
        return True
    except (InvalidSignature, binascii.Error, ValueError, TypeError):
        return False


def key_fingerprint(public_pem_str: str) -> str:
    """sha256 of the DER SubjectPublicKeyInfo: the logger key's fingerprint, printed on the
    invoice and the evidence page so a log re-signed later with another key cannot match."""
    from cryptography.hazmat.primitives import serialization
    der = load_public(public_pem_str).public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()
