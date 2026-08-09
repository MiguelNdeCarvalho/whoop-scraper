"""Persistent audit records for scraper executions."""

from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

Connection = psycopg.Connection[tuple[object, ...]]


class SyncRunError(RuntimeError):
    """Base class for invalid sync-run transitions."""


class UnknownSyncRunError(SyncRunError):
    """Raised when a requested sync run does not exist."""


class SyncRunAlreadyFinalizedError(SyncRunError):
    """Raised when code attempts to rewrite a terminal sync run."""


class SyncRunTransitionError(SyncRunError):
    """Raised when a guarded running-to-terminal update does not occur."""


def start_run(conn: Connection, start_date: str, end_date: str) -> UUID:
    """Create and commit a running sync audit record."""
    run_id = uuid4()
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO whoop_sync_runs
               (id,requested_start,requested_end,status)
               VALUES (%s,%s,%s,'running')""",
            (run_id, start_date, end_date),
        )
    conn.commit()
    return run_id


def _lock_running_run(conn: Connection, run_id: UUID) -> None:
    """Lock a run row and require it to still be running."""
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM whoop_sync_runs WHERE id=%s FOR UPDATE", (run_id,))
        row = cur.fetchone()
    if row is None:
        conn.rollback()
        raise UnknownSyncRunError(f"Unknown sync run: {run_id}")
    if row[0] != "running":
        conn.rollback()
        raise SyncRunAlreadyFinalizedError(
            f"Sync run {run_id} is already terminal with status {row[0]!r}"
        )


def finish_run(
    conn: Connection,
    run_id: UUID,
    endpoints: dict[str, dict[str, Any]],
) -> str:
    """Finalize a running run as success, partial, or failed."""
    succeeded = sum(bool(item.get("success")) for item in endpoints.values())
    failed = len(endpoints) - succeeded
    status = "success" if failed == 0 else ("partial" if succeeded else "failed")
    total = sum(int(item.get("records", 0)) for item in endpoints.values())
    written = sum(int(item.get("written", 0)) for item in endpoints.values())
    errors = [
        {"endpoint": name, "error": str(item.get("error", "endpoint failed"))[:200]}
        for name, item in endpoints.items()
        if not item.get("success")
    ]
    counts = {
        name: {
            "success": bool(item.get("success")),
            "records": int(item.get("records", 0)),
            "written": int(item.get("written", 0)),
        }
        for name, item in endpoints.items()
    }
    _lock_running_run(conn, run_id)
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE whoop_sync_runs SET finished_at=NOW(),status=%s,
               endpoint_counts=%s,endpoints_succeeded=%s,endpoints_failed=%s,
               records_total=%s,records_written=%s,errors=%s,updated_at=NOW()
               WHERE id=%s AND status='running' RETURNING status""",
            (status, Jsonb(counts), succeeded, failed, total, written, Jsonb(errors), run_id),
        )
        updated = cur.fetchone()
    if updated is None:
        conn.rollback()
        raise SyncRunTransitionError(f"Sync run {run_id} did not transition from running")
    conn.commit()
    return status


def fail_run(
    conn: Connection,
    run_id: UUID,
    endpoints: dict[str, dict[str, Any]],
) -> None:
    """Finalize a running run as failed after a fatal exception."""
    succeeded = sum(bool(item.get("success")) for item in endpoints.values())
    endpoint_failures = sum(not bool(item.get("success")) for item in endpoints.values())
    total = sum(int(item.get("records", 0)) for item in endpoints.values())
    written = sum(int(item.get("written", 0)) for item in endpoints.values())
    counts = {
        name: {
            "success": bool(item.get("success")),
            "records": int(item.get("records", 0)),
            "written": int(item.get("written", 0)),
        }
        for name, item in endpoints.items()
    }
    errors = [
        {"endpoint": name, "error": str(item.get("error", "endpoint failed"))[:200]}
        for name, item in endpoints.items()
        if not item.get("success")
    ]
    errors.append({"endpoint": "run", "error": "fatal run error"})
    _lock_running_run(conn, run_id)
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE whoop_sync_runs SET finished_at=NOW(),status='failed',
               endpoint_counts=%s,endpoints_succeeded=%s,endpoints_failed=%s,
               records_total=%s,records_written=%s,errors=%s,updated_at=NOW()
               WHERE id=%s AND status='running' RETURNING status""",
            (
                Jsonb(counts),
                succeeded,
                endpoint_failures,
                total,
                written,
                Jsonb(errors),
                run_id,
            ),
        )
        updated = cur.fetchone()
    if updated is None:
        conn.rollback()
        raise SyncRunTransitionError(f"Sync run {run_id} did not transition from running")
    conn.commit()
