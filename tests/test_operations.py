from typing import Any

import pytest
from psycopg.types.json import Jsonb

from whoop_scraper.db import operations


class Cursor:
    def __init__(self, conn: "Connection") -> None:
        self.conn = conn
        self.rowcount = 0

    def __enter__(self) -> "Cursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.calls.append((sql, params))
        if "INSERT INTO whoop_body_measurement" in sql:
            assert isinstance(params, dict)
            raw = params["raw_payload"]
            assert isinstance(raw, Jsonb)
            state = (
                params["height_meter"],
                params["weight_kilogram"],
                params["max_heart_rate"],
                raw.obj,
            )
            prior = self.conn.body.get(str(params["user_id"]))
            if prior != state:
                self.conn.body[str(params["user_id"])] = state
                self.conn.body_rows += 1
                self.rowcount = 1
            else:
                self.rowcount = 0
            return
        if "INSERT INTO whoop_" in sql and isinstance(params, dict) and "raw_payload" in params:
            table = sql.split("INSERT INTO whoop_", 1)[1].split()[0]
            key = params.get("id", params.get("cycle_id", params.get("user_id")))
            raw = params["raw_payload"]
            assert isinstance(raw, Jsonb)
            state_key = (table, str(key))
            prior = self.conn.rows.get(state_key)
            incoming_timestamp = params.get("updated_at")
            if prior is None:
                self.conn.rows[state_key] = (raw.obj, incoming_timestamp)
                self.rowcount = 1
            elif prior[0] == raw.obj:
                self.rowcount = 0
            elif prior[1] is None or incoming_timestamp > prior[1]:
                self.conn.rows[state_key] = (raw.obj, incoming_timestamp)
                self.rowcount = 1
            else:
                self.rowcount = 0
        else:
            self.rowcount = 1


class Connection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.body: dict[str, tuple[Any, ...]] = {}
        self.body_rows = 0
        self.rows: dict[tuple[str, str], tuple[Any, Any]] = {}
        self.commits = 0

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.commits += 1


def test_body_without_user_id_uses_profile_identity_and_keeps_raw_unchanged() -> None:
    conn = Connection()
    body = {"height_meter": 1.8, "weight_kilogram": 80, "max_heart_rate": 190}
    assert operations.upsert_body_measurement(conn, body, "profile-user") == 1  # type: ignore[arg-type]
    assert operations.upsert_body_measurement(conn, body, "profile-user") == 0  # type: ignore[arg-type]
    corrected = {**body, "weight_kilogram": 79}
    assert operations.upsert_body_measurement(conn, corrected, "profile-user") == 1  # type: ignore[arg-type]
    assert conn.body_rows == 2
    insert_sql, params = next(call for call in conn.calls if "INSERT INTO" in call[0])
    assert params["raw_payload"].obj == body
    assert "user_id" not in params["raw_payload"].obj
    assert "::varchar(100)" in insert_sql
    assert "::jsonb" in insert_sql
    sql = " ".join(call[0] for call in conn.calls)
    assert "DELETE" not in sql
    assert "pg_advisory_xact_lock" in sql


def test_body_requires_a_confirmed_profile_identity_instead_of_payload_identity() -> None:
    conn = Connection()
    with pytest.raises(ValueError, match="confirmed profile user_id"):
        operations.upsert_body_measurement(  # type: ignore[arg-type]
            conn, {"weight_kilogram": 80, "user_id": "untrusted-body-user"}, ""
        )
    assert conn.calls == []


def test_missing_required_identity_is_rejected_before_sql() -> None:
    conn = Connection()
    with pytest.raises(ValueError, match="user_id"):
        operations.upsert_cycles(conn, [{"id": "cycle", "start": "2024-01-01"}])  # type: ignore[arg-type]
    assert conn.calls == []


@pytest.mark.parametrize(
    ("upsert", "record"),
    [
        (operations.upsert_cycles, {"id": "c", "user_id": "u", "start": "2024-01-01"}),
        (operations.upsert_recovery, {"cycle_id": "c", "user_id": "u"}),
        (operations.upsert_sleep, {"id": "s", "user_id": "u", "start": "2024-01-01"}),
        (operations.upsert_workouts, {"id": "w", "user_id": "u", "start": "2024-01-01"}),
    ],
)
def test_collection_upserts_require_source_updated_at(upsert: Any, record: dict[str, Any]) -> None:
    conn = Connection()
    with pytest.raises(ValueError, match="updated_at"):
        upsert(conn, [record])
    assert conn.calls == []


def test_collection_upserts_only_accept_strictly_newer_corrections() -> None:
    cases = [
        (
            operations.upsert_cycles,
            {"id": "c", "user_id": "u", "start": "2024-01-01", "score": {}},
            "end",
        ),
        (
            operations.upsert_recovery,
            {"cycle_id": "c", "user_id": "u", "score": {}},
            "sleep_id",
        ),
        (
            operations.upsert_sleep,
            {"id": "s", "user_id": "u", "start": "2024-01-01", "score": {}},
            "end",
        ),
        (
            operations.upsert_workouts,
            {"id": "w", "user_id": "u", "start": "2024-01-01", "score": {}},
            "end",
        ),
    ]
    for upsert, record, correction_field in cases:
        conn = Connection()
        current = {**record, "updated_at": "2024-01-02T00:00:00Z"}
        assert upsert(conn, [current]) == 1  # type: ignore[arg-type]
        assert upsert(conn, [current]) == 0  # type: ignore[arg-type]
        assert (
            upsert(  # type: ignore[arg-type]
                conn,
                [
                    {
                        **record,
                        correction_field: "stale",
                        "updated_at": "2024-01-01T00:00:00Z",
                    }
                ],
            )
            == 0
        )
        assert (
            upsert(  # type: ignore[arg-type]
                conn,
                [
                    {
                        **record,
                        correction_field: "equal",
                        "updated_at": "2024-01-02T00:00:00Z",
                    }
                ],
            )
            == 0
        )
        assert (
            upsert(  # type: ignore[arg-type]
                conn,
                [
                    {
                        **record,
                        correction_field: "new",
                        "updated_at": "2024-01-03T00:00:00Z",
                    }
                ],
            )
            == 1
        )
        sql = " ".join(call[0] for call in conn.calls)
        assert "EXCLUDED.source_updated_at > target.source_updated_at" in sql


def test_cycle_upsert_updates_all_fields_and_explicit_nulls() -> None:
    conn = Connection()
    record = {
        "id": "cycle",
        "user_id": "user",
        "start": "2024-01-01T00:00:00Z",
        "end": None,
        "timezone_offset": None,
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-02T00:00:00Z",
        "score_state": "SCORED",
        "score": None,
    }
    assert operations.upsert_cycles(conn, [record]) == 1  # type: ignore[arg-type]
    sql, params = conn.calls[0]
    assert "user_id=EXCLUDED.user_id" in sql
    assert "timezone_offset=EXCLUDED.timezone_offset" in sql
    assert "raw_payload IS DISTINCT FROM" in sql
    assert params["end"] is None
    assert params["raw_payload"].obj == record


def test_sleep_and_workout_include_documented_fields_and_zone_durations() -> None:
    conn = Connection()
    operations.upsert_sleep(  # type: ignore[arg-type]
        conn,
        [
            {
                "id": "s",
                "user_id": "u",
                "cycle_id": "c",
                "start": "2024-01-01",
                "updated_at": "2024-01-02T00:00:00Z",
                "score": {},
            }
        ],
    )
    workout = {
        "id": "w",
        "user_id": "u",
        "start": "2024-01-01",
        "sport_name": "Running",
        "updated_at": "2024-01-02T00:00:00Z",
        "score": {"zone_durations": {"zone_five_milli": 123}},
    }
    operations.upsert_workouts(conn, [workout])  # type: ignore[arg-type]
    sql = " ".join(call[0] for call in conn.calls)
    assert "cycle_id" in sql
    assert "sport_name" in sql
    assert "score_state" in sql
    workout_params = conn.calls[-1][1]
    assert workout_params["zone_five_milli"] == 123
    assert workout_params["raw_payload"].obj == workout


def test_workout_legacy_zone_duration_fallback() -> None:
    conn = Connection()
    operations.upsert_workouts(  # type: ignore[arg-type]
        conn,
        [
            {
                "id": "w",
                "user_id": "u",
                "start": "2024-01-01",
                "updated_at": "2024-01-02T00:00:00Z",
                "score": {"zone_duration": {"zone_one_milli": 42}},
            }
        ],
    )
    assert conn.calls[-1][1]["zone_one_milli"] == 42
