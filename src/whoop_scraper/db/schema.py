"""Versioned, checksum-verified PostgreSQL schema migrations."""

import hashlib
import logging
from pathlib import Path

import psycopg

logger = logging.getLogger(__name__)
_MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_GLOB = "[0-9][0-9][0-9][0-9]_*.sql"
_LOCK_ID = 8_972_004_211


def _migrations() -> list[tuple[str, str, str]]:
    migrations: list[tuple[str, str, str]] = []
    for path in sorted(_MIGRATIONS_DIR.glob(_MIGRATION_GLOB)):
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode()).hexdigest()
        migrations.append((path.stem, checksum, sql))
    if not migrations:
        raise RuntimeError("No database migrations were packaged")
    return migrations


def get_schema_sql() -> str:
    """Return all migration SQL for inspection; execution uses :func:`init_schema`."""
    return "\n\n".join(f"-- migration: {version}\n{sql}" for version, _, sql in _migrations())


def init_schema(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    """Apply pending migrations in order, preserving legacy data.

    Each migration runs in its own transaction. An advisory lock serializes
    concurrent initializers and stored checksums detect modified migrations.
    """
    # A session lock must precede even the bootstrap CREATE: PostgreSQL's
    # CREATE TABLE IF NOT EXISTS can still race on internal catalog rows.
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
    conn.commit()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS whoop_schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        conn.commit()

        for version, checksum, sql in _migrations():
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT checksum FROM whoop_schema_migrations WHERE version = %s",
                        (version,),
                    )
                    row = cur.fetchone()
                    if row is not None:
                        if row[0] != checksum:
                            raise RuntimeError(f"Migration checksum mismatch: {version}")
                        conn.commit()
                        continue
                    logger.info("Applying database migration %s", version)
                    cur.execute(sql)
                    cur.execute(
                        "INSERT INTO whoop_schema_migrations(version, checksum) VALUES (%s, %s)",
                        (version, checksum),
                    )
                # Keep the migration transaction boundary independent while the
                # session-level bootstrap lock remains held across commits.
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    finally:
        # Release explicitly because pooled/long-lived connections may outlive
        # this call. Rollback first also recovers from an aborted transaction.
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
        conn.commit()
