"""Settings from environment (.env in dev). Secrets are read here and nowhere else; never log them."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

_DEV_APP_URL = "postgresql://coldproof_app:app_dev_pw@localhost:5432/coldproof"
_DEV_OWNER_URL = "postgresql://coldproof_owner:owner_dev_pw@localhost:5432/coldproof"


@dataclass(frozen=True)
class Settings:
    database_url: str
    migration_database_url: str
    app_base_url: str
    demo_mode: bool   # enables admin-only simulated locations on demo shipments. OFF in production.


def load() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", _DEV_APP_URL),
        migration_database_url=os.environ.get("MIGRATION_DATABASE_URL", _DEV_OWNER_URL),
        app_base_url=os.environ.get("APP_BASE_URL", "http://localhost:8000"),
        demo_mode=os.environ.get("DEMO_MODE", "false").lower() == "true",
    )


settings = load()
