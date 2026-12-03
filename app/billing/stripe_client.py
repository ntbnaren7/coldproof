"""Stripe clients for the two roles (HANDOFF 12.1), one pinned API version, test keys only.

* exporter role: the exporter's own Stripe account (quotes, invoices, deposit, credit notes).
  The key is stored ENCRYPTED in `exporters.stripe_restricted_key_enc` (Fernet, rule 17) and is
  never logged or sent to a browser.
* platform role: our company's account (usage meters, step 8).
This build uses one sandbox for both roles (decision log); every object carries metadata
`coldproof_role` so they never mix.

Every write goes through `idem(...)`: a deterministic idempotency key `{shipment}:{step}:{tag}`
(rule 6), so a retried call after a crash never creates a second object.
"""

import os
import re
from typing import Any

import stripe
from cryptography.fernet import Fernet, InvalidToken

_KEY_RE = re.compile(r"^(sk|rk)_test_[A-Za-z0-9]+$")


class StripeConfigError(RuntimeError):
    pass


def api_version() -> str:
    v = os.environ.get("STRIPE_API_VERSION", "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(\.[a-z]+)?", v):
        raise StripeConfigError("STRIPE_API_VERSION must be pinned (e.g. 2026-11-18.endive)")
    return v


def check_key(key: str | None) -> str:
    """Test-mode keys only. A live key is refused outright in this build."""
    if not key:
        raise StripeConfigError("Stripe key missing")
    if key.startswith(("sk_live_", "rk_live_")):
        raise StripeConfigError("live Stripe keys are refused: this build runs in test mode only")
    if not _KEY_RE.match(key):
        raise StripeConfigError("Stripe key must be a secret or restricted test key")
    return key


def _fernet() -> Fernet:
    k = os.environ.get("FERNET_KEY", "")
    try:
        return Fernet(k.encode())
    except (ValueError, TypeError) as e:
        raise StripeConfigError("FERNET_KEY must be a Fernet key "
                                "(python -c 'from cryptography.fernet import Fernet; "
                                "print(Fernet.generate_key().decode())')") from e


def encrypt_key(key: str) -> str:
    return _fernet().encrypt(check_key(key).encode()).decode()


def decrypt_key(token: str) -> str:
    try:
        return check_key(_fernet().decrypt(token.encode()).decode())
    except InvalidToken as e:
        raise StripeConfigError("stored exporter key cannot be decrypted with FERNET_KEY") from e


def store_exporter_key(conn, exporter_id: str, key: str) -> None:
    conn.execute("UPDATE exporters SET stripe_restricted_key_enc = %s WHERE id = %s",
                 (encrypt_key(key), exporter_id))


def client_for_exporter(conn, exporter_id: str) -> Any:
    row = conn.execute("SELECT stripe_restricted_key_enc FROM exporters WHERE id = %s",
                       (exporter_id,)).fetchone()
    if row is None or not row["stripe_restricted_key_enc"]:
        raise StripeConfigError(f"exporter {exporter_id} has no Stripe key on file")
    return stripe.StripeClient(decrypt_key(row["stripe_restricted_key_enc"]),
                               stripe_version=api_version())


def platform_client() -> Any:
    return stripe.StripeClient(check_key(os.environ.get("PLATFORM_STRIPE_SECRET_KEY")),
                               stripe_version=api_version())


def webhook_secret(role: str) -> str:
    name = {"exporter": "EXPORTER_STRIPE_WEBHOOK_SECRET",
            "platform": "PLATFORM_STRIPE_WEBHOOK_SECRET"}[role]
    v = os.environ.get(name, "")
    if not v.startswith("whsec_") or len(v) < 20:
        raise StripeConfigError(f"{name} is not set")
    return v


def idem(shipment_id: str, step: str, tag: str = "") -> dict[str, str]:
    """Request options with a deterministic idempotency key (rule 6)."""
    key = f"{shipment_id}:{step}" + (f":{tag}" if tag else "")
    return {"idempotency_key": key}
