import secrets


def new_id(prefix: str) -> str:
    """e.g. shp_3f9a0c1d2e4b5a69"""
    return f"{prefix}_{secrets.token_hex(8)}"


def new_token() -> str:
    """Unguessable token for links such as the evidence page (rule 19)."""
    return secrets.token_urlsafe(32)
