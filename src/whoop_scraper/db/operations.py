"""Idempotent database writes for complete WHOOP snapshots."""

import logging
from collections.abc import Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)
Connection = psycopg.Connection[tuple[object, ...]]


def _required(data: Mapping[str, Any], *fields: str) -> None:
    missing = [field for field in fields if data.get(field) in (None, "")]
    if missing:
        raise ValueError(f"WHOOP payload is missing required field(s): {', '.join(missing)}")


def _nested(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"WHOOP payload field {key!r} must be an object")
    return value


def upsert_user_profile(conn: Connection, data: dict[str, Any]) -> int:
    """Insert or update a complete user profile snapshot."""
    _required(data, "user_id")
    params = {
        "user_id": data["user_id"],
        "email": data.get("email"),
        "first_name": data.get("first_name"),
        "last_name": data.get("last_name"),
        "source_created_at": data.get("created_at"),
        "source_updated_at": data.get("updated_at"),
        "raw_payload": Jsonb(data),
    }
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO whoop_user_profile AS target
              (user_id,email,first_name,last_name,source_created_at,source_updated_at,raw_payload)
            VALUES (%(user_id)s,%(email)s,%(first_name)s,%(last_name)s,
                    %(source_created_at)s,%(source_updated_at)s,%(raw_payload)s)
            ON CONFLICT (user_id) DO UPDATE SET
              email=EXCLUDED.email, first_name=EXCLUDED.first_name, last_name=EXCLUDED.last_name,
              source_created_at=EXCLUDED.source_created_at,
              source_updated_at=EXCLUDED.source_updated_at, raw_payload=EXCLUDED.raw_payload,
              updated_at=NOW()
            WHERE target.raw_payload IS DISTINCT FROM EXCLUDED.raw_payload
            """,
            params,
        )
        changed = cur.rowcount
    conn.commit()
    return changed


def upsert_body_measurement(
    conn: Connection, data: dict[str, Any], confirmed_user_id: str | int
) -> int:
    """Append a body snapshot using identity confirmed by the current profile fetch."""
    if confirmed_user_id in (None, ""):
        raise ValueError("A confirmed profile user_id is required for a body measurement")
    params = {
        "user_id": str(confirmed_user_id),
        "height_meter": data.get("height_meter"),
        "weight_kilogram": data.get("weight_kilogram"),
        "max_heart_rate": data.get("max_heart_rate"),
        # Body responses do not contain user_id. Preserve the exact response object.
        "raw_payload": Jsonb(data),
    }
    with conn.cursor() as cur:
        # Serializes observations for one user and prevents concurrent duplicates.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s::text))", (str(confirmed_user_id),))
        cur.execute(
            """
            INSERT INTO whoop_body_measurement
              (user_id,height_meter,weight_kilogram,max_heart_rate,observed_at,ingested_at,raw_payload)
            SELECT %(user_id)s::varchar(100),%(height_meter)s::decimal(5,3),
                   %(weight_kilogram)s::decimal(6,2),%(max_heart_rate)s::integer,
                   NOW(),NOW(),%(raw_payload)s::jsonb
            WHERE NOT EXISTS (
              SELECT 1 FROM (
                SELECT height_meter,weight_kilogram,max_heart_rate,raw_payload
                FROM whoop_body_measurement
                WHERE user_id=%(user_id)s::varchar(100)
                ORDER BY observed_at DESC,id DESC LIMIT 1
              ) latest
              WHERE (latest.height_meter,latest.weight_kilogram,latest.max_heart_rate,
                     latest.raw_payload)
                IS NOT DISTINCT FROM
                (%(height_meter)s::decimal(5,3),%(weight_kilogram)s::decimal(6,2),
                 %(max_heart_rate)s::integer,%(raw_payload)s::jsonb)
            )
            """,
            params,
        )
        changed = cur.rowcount
    conn.commit()
    return changed


def _validate_records(records: list[dict[str, Any]], *required: str) -> None:
    for record in records:
        _required(record, *required)


def upsert_cycles(conn: Connection, records: list[dict[str, Any]]) -> int:
    """Upsert complete cycle snapshots, including explicit null corrections."""
    _validate_records(records, "id", "user_id", "start", "updated_at")
    changed = 0
    with conn.cursor() as cur:
        for record in records:
            score = _nested(record, "score")
            cur.execute(
                """
                INSERT INTO whoop_cycle AS target
                  (id,user_id,start_time,end_time,timezone_offset,source_created_at,
                   source_updated_at,score_state,score_strain,score_kilojoule,
                   score_average_heart_rate,score_max_heart_rate,raw_payload)
                VALUES (%(id)s,%(user_id)s,%(start)s,%(end)s,%(timezone_offset)s,%(created_at)s,
                        %(updated_at)s,%(score_state)s,%(strain)s,%(kilojoule)s,
                        %(average_heart_rate)s,%(max_heart_rate)s,%(raw_payload)s)
                ON CONFLICT (id) DO UPDATE SET
                  user_id=EXCLUDED.user_id,start_time=EXCLUDED.start_time,end_time=EXCLUDED.end_time,
                  timezone_offset=EXCLUDED.timezone_offset,source_created_at=EXCLUDED.source_created_at,
                  source_updated_at=EXCLUDED.source_updated_at,score_state=EXCLUDED.score_state,
                  score_strain=EXCLUDED.score_strain,score_kilojoule=EXCLUDED.score_kilojoule,
                  score_average_heart_rate=EXCLUDED.score_average_heart_rate,
                  score_max_heart_rate=EXCLUDED.score_max_heart_rate,raw_payload=EXCLUDED.raw_payload,
                  updated_at=NOW()
                WHERE target.raw_payload IS DISTINCT FROM EXCLUDED.raw_payload
                  AND (target.source_updated_at IS NULL
                       OR EXCLUDED.source_updated_at > target.source_updated_at)
                """,
                {
                    "id": record["id"],
                    "user_id": record["user_id"],
                    "start": record["start"],
                    "end": record.get("end"),
                    "timezone_offset": record.get("timezone_offset"),
                    "created_at": record.get("created_at"),
                    "updated_at": record.get("updated_at"),
                    "score_state": record.get("score_state"),
                    "strain": score.get("strain"),
                    "kilojoule": score.get("kilojoule"),
                    "average_heart_rate": score.get("average_heart_rate"),
                    "max_heart_rate": score.get("max_heart_rate"),
                    "raw_payload": Jsonb(record),
                },
            )
            changed += cur.rowcount
    conn.commit()
    return changed


def upsert_recovery(conn: Connection, records: list[dict[str, Any]]) -> int:
    """Upsert complete recovery snapshots."""
    _validate_records(records, "cycle_id", "user_id", "updated_at")
    changed = 0
    with conn.cursor() as cur:
        for record in records:
            score = _nested(record, "score")
            cur.execute(
                """
                INSERT INTO whoop_recovery AS target
                  (cycle_id,user_id,sleep_id,source_created_at,source_updated_at,score_state,
                   score_recovery_score,score_resting_heart_rate,score_hrv_rmssd_milli,
                   score_spo2_percentage,score_skin_temp_celsius,raw_payload)
                VALUES (%(cycle_id)s,%(user_id)s,%(sleep_id)s,%(created_at)s,%(updated_at)s,
                        %(score_state)s,%(recovery_score)s,%(resting_heart_rate)s,
                        %(hrv_rmssd_milli)s,%(spo2_percentage)s,%(skin_temp_celsius)s,%(raw_payload)s)
                ON CONFLICT (cycle_id) DO UPDATE SET
                  user_id=EXCLUDED.user_id,sleep_id=EXCLUDED.sleep_id,
                  source_created_at=EXCLUDED.source_created_at,
                  source_updated_at=EXCLUDED.source_updated_at,score_state=EXCLUDED.score_state,
                  score_recovery_score=EXCLUDED.score_recovery_score,
                  score_resting_heart_rate=EXCLUDED.score_resting_heart_rate,
                  score_hrv_rmssd_milli=EXCLUDED.score_hrv_rmssd_milli,
                  score_spo2_percentage=EXCLUDED.score_spo2_percentage,
                  score_skin_temp_celsius=EXCLUDED.score_skin_temp_celsius,
                  raw_payload=EXCLUDED.raw_payload,updated_at=NOW()
                WHERE target.raw_payload IS DISTINCT FROM EXCLUDED.raw_payload
                  AND (target.source_updated_at IS NULL
                       OR EXCLUDED.source_updated_at > target.source_updated_at)
                """,
                {
                    "cycle_id": record["cycle_id"],
                    "user_id": record["user_id"],
                    "sleep_id": record.get("sleep_id"),
                    "created_at": record.get("created_at"),
                    "updated_at": record.get("updated_at"),
                    "score_state": record.get("score_state"),
                    "recovery_score": score.get("recovery_score"),
                    "resting_heart_rate": score.get("resting_heart_rate"),
                    "hrv_rmssd_milli": score.get("hrv_rmssd_milli"),
                    "spo2_percentage": score.get("spo2_percentage"),
                    "skin_temp_celsius": score.get("skin_temp_celsius"),
                    "raw_payload": Jsonb(record),
                },
            )
            changed += cur.rowcount
    conn.commit()
    return changed


def upsert_sleep(conn: Connection, records: list[dict[str, Any]]) -> int:
    """Upsert complete sleep snapshots."""
    _validate_records(records, "id", "user_id", "start", "updated_at")
    changed = 0
    with conn.cursor() as cur:
        for record in records:
            score = _nested(record, "score")
            stage = _nested(score, "stage_summary")
            needed = _nested(score, "sleep_needed")
            params: dict[str, Any] = {
                "id": record["id"],
                "user_id": record["user_id"],
                "cycle_id": record.get("cycle_id"),
                "start": record["start"],
                "end": record.get("end"),
                "timezone_offset": record.get("timezone_offset"),
                "nap": record.get("nap"),
                "created_at": record.get("created_at"),
                "updated_at": record.get("updated_at"),
                "score_state": record.get("score_state"),
                "raw_payload": Jsonb(record),
                "respiratory_rate": score.get("respiratory_rate"),
                "sleep_performance_percentage": score.get("sleep_performance_percentage"),
                "sleep_consistency_percentage": score.get("sleep_consistency_percentage"),
                "sleep_efficiency_percentage": score.get("sleep_efficiency_percentage"),
            }
            for key in (
                "total_in_bed_time_milli",
                "total_awake_time_milli",
                "total_no_data_time_milli",
                "total_light_sleep_time_milli",
                "total_slow_wave_sleep_time_milli",
                "total_rem_sleep_time_milli",
                "sleep_cycle_count",
                "disturbance_count",
            ):
                params[key] = stage.get(key)
            for key in (
                "baseline_milli",
                "need_from_sleep_debt_milli",
                "need_from_recent_strain_milli",
                "need_from_recent_nap_milli",
            ):
                params[key] = needed.get(key)
            columns = """id,user_id,cycle_id,start_time,end_time,timezone_offset,nap,
              source_created_at,
              source_updated_at,score_state,score_stage_summary_total_in_bed_time_milli,
              score_stage_summary_total_awake_time_milli,score_stage_summary_total_no_data_time_milli,
              score_stage_summary_total_light_sleep_time_milli,
              score_stage_summary_total_slow_wave_sleep_time_milli,
              score_stage_summary_total_rem_sleep_time_milli,score_stage_summary_sleep_cycle_count,
              score_stage_summary_disturbance_count,score_sleep_needed_baseline_milli,
              score_sleep_needed_need_from_sleep_debt_milli,score_sleep_needed_need_from_recent_strain_milli,
              score_sleep_needed_need_from_recent_nap_milli,score_respiratory_rate,
              score_sleep_performance_percentage,score_sleep_consistency_percentage,
              score_sleep_efficiency_percentage,raw_payload"""
            values = """%(id)s,%(user_id)s,%(cycle_id)s,%(start)s,%(end)s,
              %(timezone_offset)s,%(nap)s,
              %(created_at)s,%(updated_at)s,%(score_state)s,%(total_in_bed_time_milli)s,
              %(total_awake_time_milli)s,%(total_no_data_time_milli)s,%(total_light_sleep_time_milli)s,
              %(total_slow_wave_sleep_time_milli)s,%(total_rem_sleep_time_milli)s,%(sleep_cycle_count)s,
              %(disturbance_count)s,%(baseline_milli)s,%(need_from_sleep_debt_milli)s,
              %(need_from_recent_strain_milli)s,%(need_from_recent_nap_milli)s,%(respiratory_rate)s,
              %(sleep_performance_percentage)s,%(sleep_consistency_percentage)s,
              %(sleep_efficiency_percentage)s,%(raw_payload)s"""
            updates = ",".join(
                f"{column}=EXCLUDED.{column}"
                for column in [part.strip() for part in columns.split(",")][1:]
            )
            cur.execute(
                f"""INSERT INTO whoop_sleep AS target ({columns}) VALUES ({values})
                ON CONFLICT (id) DO UPDATE SET {updates},updated_at=NOW()
                WHERE target.raw_payload IS DISTINCT FROM EXCLUDED.raw_payload
                  AND (target.source_updated_at IS NULL
                       OR EXCLUDED.source_updated_at > target.source_updated_at)""",
                params,
            )
            changed += cur.rowcount
    conn.commit()
    return changed


def upsert_workouts(conn: Connection, records: list[dict[str, Any]]) -> int:
    """Upsert complete workout snapshots."""
    _validate_records(records, "id", "user_id", "start", "updated_at")
    changed = 0
    with conn.cursor() as cur:
        for record in records:
            score = _nested(record, "score")
            zone_value = score.get("zone_durations", score.get("zone_duration"))
            if zone_value is None:
                zones: Mapping[str, Any] = {}
            elif isinstance(zone_value, Mapping):
                zones = zone_value
            else:
                raise ValueError("WHOOP workout score zone durations must be an object")
            params: dict[str, Any] = {
                "id": record["id"],
                "user_id": record["user_id"],
                "start": record["start"],
                "end": record.get("end"),
                "timezone_offset": record.get("timezone_offset"),
                "sport_id": record.get("sport_id"),
                "sport_name": record.get("sport_name"),
                "created_at": record.get("created_at"),
                "updated_at": record.get("updated_at"),
                "score_state": record.get("score_state"),
                "raw_payload": Jsonb(record),
            }
            for key in (
                "strain",
                "average_heart_rate",
                "max_heart_rate",
                "kilojoule",
                "percent_recorded",
                "distance_meter",
                "altitude_gain_meter",
                "altitude_change_meter",
            ):
                params[key] = score.get(key)
            for key in (
                "zone_zero_milli",
                "zone_one_milli",
                "zone_two_milli",
                "zone_three_milli",
                "zone_four_milli",
                "zone_five_milli",
            ):
                params[key] = zones.get(key)
            columns = """id,user_id,start_time,end_time,timezone_offset,sport_id,sport_name,
              source_created_at,source_updated_at,score_state,score_strain,score_average_heart_rate,
              score_max_heart_rate,score_kilojoule,score_percent_recorded,score_distance_meter,
              score_altitude_gain_meter,score_altitude_change_meter,
              score_zone_duration_zone_zero_milli,score_zone_duration_zone_one_milli,
              score_zone_duration_zone_two_milli,score_zone_duration_zone_three_milli,
              score_zone_duration_zone_four_milli,score_zone_duration_zone_five_milli,raw_payload"""
            keys = """%(id)s,%(user_id)s,%(start)s,%(end)s,%(timezone_offset)s,
              %(sport_id)s,%(sport_name)s,
              %(created_at)s,%(updated_at)s,%(score_state)s,%(strain)s,%(average_heart_rate)s,
              %(max_heart_rate)s,%(kilojoule)s,%(percent_recorded)s,%(distance_meter)s,
              %(altitude_gain_meter)s,%(altitude_change_meter)s,%(zone_zero_milli)s,%(zone_one_milli)s,
              %(zone_two_milli)s,%(zone_three_milli)s,%(zone_four_milli)s,%(zone_five_milli)s,%(raw_payload)s"""
            updates = ",".join(
                f"{column}=EXCLUDED.{column}"
                for column in [part.strip() for part in columns.split(",")][1:]
            )
            cur.execute(
                f"""INSERT INTO whoop_workout AS target ({columns}) VALUES ({keys})
                ON CONFLICT (id) DO UPDATE SET {updates},updated_at=NOW()
                WHERE target.raw_payload IS DISTINCT FROM EXCLUDED.raw_payload
                  AND (target.source_updated_at IS NULL
                       OR EXCLUDED.source_updated_at > target.source_updated_at)""",
                params,
            )
            changed += cur.rowcount
    conn.commit()
    return changed
