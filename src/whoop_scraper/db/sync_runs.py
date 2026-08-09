"""Persistent audit records for scraper executions."""

from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

Connection = psycopg.Connection[tuple[object, ...]]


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


def finish_run(
    conn: Connection,
    run_id: UUID,
    endpoints: dict[str, dict[str, Any]],
) -> str:
    """Finalize a run as success, partial, or failed and return that status."""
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
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE whoop_sync_runs SET finished_at=NOW(),status=%s,
               endpoint_counts=%s,endpoints_succeeded=%s,endpoints_failed=%s,
               records_total=%s,records_written=%s,errors=%s,updated_at=NOW() WHERE id=%s""",
            (status, Jsonb(counts), succeeded, failed, total, written, Jsonb(errors), run_id),
        )
    conn.commit()
    return status


def fail_run(
    conn: Connection,
    run_id: UUID,
    endpoints: dict[str, dict[str, Any]],
) -> None:
    """Best-effort finalization for a fatal exception after a run started."""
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
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE whoop_sync_runs SET finished_at=NOW(),status='failed',
               endpoint_counts=%s,endpoints_succeeded=%s,endpoints_failed=%s,
               records_total=%s,records_written=%s,errors=%s,updated_at=NOW() WHERE id=%s""",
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
    conn.commit()
