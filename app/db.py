"""Database connections and the SQL migration runner.

The running app connects as `coldproof_app` (no UPDATE/DELETE on append-only tables).
Migrations run as the owner role.

    python -m app.db migrate
"""

import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import config

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def connect(url: str | None = None, autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(
        url or config.settings.database_url, row_factory=dict_row, autocommit=autocommit
    )


def migrate(owner_url: str | None = None) -> list[str]:
    """Apply numbered .sql files not yet applied. Each file runs in its own transaction."""
    applied_now: list[str] = []
    with connect(owner_url or config.settings.migration_database_url) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.commit()
        done = {r["filename"] for r in conn.execute("SELECT filename FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text())
                conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))
            applied_now.append(path.name)
    return applied_now


def reset_schema(owner_url: str) -> None:
    """Drop and recreate the public schema. Tests only."""
    with connect(owner_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")


if __name__ == "__main__":
    if sys.argv[1:] == ["migrate"]:
        names = migrate()
        print("applied:", ", ".join(names) if names else "nothing (up to date)")
    else:
        sys.exit("usage: python -m app.db migrate")
