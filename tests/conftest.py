import os

# Point the app at the test database BEFORE anything imports app.config.
TEST_APP_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://coldproof_app:app_dev_pw@localhost:5432/coldproof_test")
TEST_OWNER_URL = os.environ.get(
    "TEST_MIGRATION_DATABASE_URL",
    "postgresql://coldproof_owner:owner_dev_pw@localhost:5432/coldproof_test")
os.environ["DATABASE_URL"] = TEST_APP_URL
os.environ["MIGRATION_DATABASE_URL"] = TEST_OWNER_URL
# Dev .env values must not leak into tests (load_dotenv never overrides what is already set).
os.environ["DASHBOARD_PASSWORD"] = ""
os.environ["DEMO_MODE"] = "false"

import pytest  # noqa: E402

from app import db  # noqa: E402


@pytest.fixture(scope="session")
def migrated():
    db.reset_schema(TEST_OWNER_URL)
    db.migrate(TEST_OWNER_URL)
    return True


@pytest.fixture
def owner_conn(migrated):
    """Superuser connection: plays the insider / DBA in tamper tests."""
    with db.connect(TEST_OWNER_URL, autocommit=True) as c:
        yield c


@pytest.fixture
def conn(migrated, owner_conn):
    """App-role connection on a freshly truncated + seeded database."""
    tables = [r["tablename"] for r in owner_conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        " AND tablename <> 'schema_migrations'")]
    owner_conn.execute(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")
    import seed
    with db.connect() as c:
        seed.run(c)
        c.commit()
        yield c
