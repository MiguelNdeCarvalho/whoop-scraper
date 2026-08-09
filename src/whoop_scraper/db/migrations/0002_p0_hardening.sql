-- Additive hardening migration. Existing local created_at/updated_at columns are
-- retained; source_* columns hold WHOOP timestamps and raw_payload is authoritative.
ALTER TABLE whoop_user_profile ADD COLUMN IF NOT EXISTS source_created_at TIMESTAMPTZ;
ALTER TABLE whoop_user_profile ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ;
ALTER TABLE whoop_user_profile ADD COLUMN IF NOT EXISTS raw_payload JSONB;
UPDATE whoop_user_profile SET raw_payload = jsonb_strip_nulls(jsonb_build_object(
  'user_id', user_id, 'email', email, 'first_name', first_name, 'last_name', last_name,
  '_whoop_scraper_legacy_reconstructed', true))
WHERE raw_payload IS NULL;
ALTER TABLE whoop_user_profile ALTER COLUMN raw_payload SET NOT NULL;

ALTER TABLE whoop_body_measurement ADD COLUMN IF NOT EXISTS observed_at TIMESTAMPTZ;
ALTER TABLE whoop_body_measurement ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ DEFAULT NOW();
ALTER TABLE whoop_body_measurement ADD COLUMN IF NOT EXISTS raw_payload JSONB;
UPDATE whoop_body_measurement SET
  observed_at = COALESCE(observed_at, updated_at, created_at, NOW()),
  ingested_at = COALESCE(ingested_at, created_at, NOW()),
  raw_payload = COALESCE(raw_payload, jsonb_strip_nulls(jsonb_build_object(
    'user_id', user_id, 'height_meter', height_meter, 'weight_kilogram', weight_kilogram,
    'max_heart_rate', max_heart_rate, '_whoop_scraper_legacy_reconstructed', true)))
WHERE observed_at IS NULL OR ingested_at IS NULL OR raw_payload IS NULL;
ALTER TABLE whoop_body_measurement ALTER COLUMN observed_at SET NOT NULL;
ALTER TABLE whoop_body_measurement ALTER COLUMN ingested_at SET NOT NULL;
ALTER TABLE whoop_body_measurement ALTER COLUMN raw_payload SET NOT NULL;
CREATE INDEX IF NOT EXISTS idx_whoop_body_user_observed
  ON whoop_body_measurement(user_id, observed_at DESC);

ALTER TABLE whoop_cycle ADD COLUMN IF NOT EXISTS source_created_at TIMESTAMPTZ;
ALTER TABLE whoop_cycle ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ;
ALTER TABLE whoop_cycle ADD COLUMN IF NOT EXISTS score_state VARCHAR(50);
ALTER TABLE whoop_cycle ADD COLUMN IF NOT EXISTS raw_payload JSONB;
UPDATE whoop_cycle SET raw_payload = jsonb_strip_nulls(jsonb_build_object(
  'id', id, 'user_id', user_id, 'start', start_time, 'end', end_time,
  'timezone_offset', timezone_offset, 'score_state', score_state,
  'score', jsonb_strip_nulls(jsonb_build_object(
    'strain', score_strain, 'kilojoule', score_kilojoule,
    'average_heart_rate', score_average_heart_rate,
    'max_heart_rate', score_max_heart_rate)),
  '_whoop_scraper_legacy_reconstructed', true))
WHERE raw_payload IS NULL;
ALTER TABLE whoop_cycle ALTER COLUMN raw_payload SET NOT NULL;

ALTER TABLE whoop_recovery ADD COLUMN IF NOT EXISTS source_created_at TIMESTAMPTZ;
ALTER TABLE whoop_recovery ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ;
ALTER TABLE whoop_recovery ADD COLUMN IF NOT EXISTS score_state VARCHAR(50);
ALTER TABLE whoop_recovery ADD COLUMN IF NOT EXISTS raw_payload JSONB;
UPDATE whoop_recovery SET raw_payload = jsonb_strip_nulls(jsonb_build_object(
  'cycle_id', cycle_id, 'user_id', user_id, 'sleep_id', sleep_id,
  'score_state', score_state,
  'score', jsonb_strip_nulls(jsonb_build_object(
    'recovery_score', score_recovery_score,
    'resting_heart_rate', score_resting_heart_rate,
    'hrv_rmssd_milli', score_hrv_rmssd_milli,
    'spo2_percentage', score_spo2_percentage,
    'skin_temp_celsius', score_skin_temp_celsius)),
  '_whoop_scraper_legacy_reconstructed', true))
WHERE raw_payload IS NULL;
ALTER TABLE whoop_recovery ALTER COLUMN raw_payload SET NOT NULL;

ALTER TABLE whoop_sleep ADD COLUMN IF NOT EXISTS source_created_at TIMESTAMPTZ;
ALTER TABLE whoop_sleep ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ;
ALTER TABLE whoop_sleep ADD COLUMN IF NOT EXISTS cycle_id VARCHAR(100);
ALTER TABLE whoop_sleep ADD COLUMN IF NOT EXISTS score_state VARCHAR(50);
ALTER TABLE whoop_sleep ADD COLUMN IF NOT EXISTS raw_payload JSONB;
UPDATE whoop_sleep SET raw_payload = jsonb_strip_nulls(jsonb_build_object(
  'id', id, 'user_id', user_id, 'cycle_id', cycle_id,
  'start', start_time, 'end', end_time, 'timezone_offset', timezone_offset, 'nap', nap,
  'score_state', score_state,
  'score', jsonb_strip_nulls(jsonb_build_object(
    'stage_summary', jsonb_strip_nulls(jsonb_build_object(
      'total_in_bed_time_milli', score_stage_summary_total_in_bed_time_milli,
      'total_awake_time_milli', score_stage_summary_total_awake_time_milli,
      'total_no_data_time_milli', score_stage_summary_total_no_data_time_milli,
      'total_light_sleep_time_milli', score_stage_summary_total_light_sleep_time_milli,
      'total_slow_wave_sleep_time_milli', score_stage_summary_total_slow_wave_sleep_time_milli,
      'total_rem_sleep_time_milli', score_stage_summary_total_rem_sleep_time_milli,
      'sleep_cycle_count', score_stage_summary_sleep_cycle_count,
      'disturbance_count', score_stage_summary_disturbance_count)),
    'sleep_needed', jsonb_strip_nulls(jsonb_build_object(
      'baseline_milli', score_sleep_needed_baseline_milli,
      'need_from_sleep_debt_milli', score_sleep_needed_need_from_sleep_debt_milli,
      'need_from_recent_strain_milli', score_sleep_needed_need_from_recent_strain_milli,
      'need_from_recent_nap_milli', score_sleep_needed_need_from_recent_nap_milli)),
    'respiratory_rate', score_respiratory_rate,
    'sleep_performance_percentage', score_sleep_performance_percentage,
    'sleep_consistency_percentage', score_sleep_consistency_percentage,
    'sleep_efficiency_percentage', score_sleep_efficiency_percentage)),
  '_whoop_scraper_legacy_reconstructed', true))
WHERE raw_payload IS NULL;
ALTER TABLE whoop_sleep ALTER COLUMN raw_payload SET NOT NULL;
CREATE INDEX IF NOT EXISTS idx_whoop_sleep_cycle_id ON whoop_sleep(cycle_id);

ALTER TABLE whoop_workout ADD COLUMN IF NOT EXISTS source_created_at TIMESTAMPTZ;
ALTER TABLE whoop_workout ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ;
ALTER TABLE whoop_workout ADD COLUMN IF NOT EXISTS sport_name VARCHAR(255);
ALTER TABLE whoop_workout ADD COLUMN IF NOT EXISTS score_state VARCHAR(50);
ALTER TABLE whoop_workout ADD COLUMN IF NOT EXISTS raw_payload JSONB;
UPDATE whoop_workout SET raw_payload = jsonb_strip_nulls(jsonb_build_object(
  'id', id, 'user_id', user_id, 'start', start_time, 'end', end_time,
  'timezone_offset', timezone_offset, 'sport_id', sport_id, 'sport_name', sport_name,
  'score_state', score_state,
  'score', jsonb_strip_nulls(jsonb_build_object(
    'strain', score_strain, 'average_heart_rate', score_average_heart_rate,
    'max_heart_rate', score_max_heart_rate, 'kilojoule', score_kilojoule,
    'percent_recorded', score_percent_recorded, 'distance_meter', score_distance_meter,
    'altitude_gain_meter', score_altitude_gain_meter,
    'altitude_change_meter', score_altitude_change_meter,
    'zone_durations', jsonb_strip_nulls(jsonb_build_object(
      'zone_zero_milli', score_zone_duration_zone_zero_milli,
      'zone_one_milli', score_zone_duration_zone_one_milli,
      'zone_two_milli', score_zone_duration_zone_two_milli,
      'zone_three_milli', score_zone_duration_zone_three_milli,
      'zone_four_milli', score_zone_duration_zone_four_milli,
      'zone_five_milli', score_zone_duration_zone_five_milli)))),
  '_whoop_scraper_legacy_reconstructed', true))
WHERE raw_payload IS NULL;
ALTER TABLE whoop_workout ALTER COLUMN raw_payload SET NOT NULL;

CREATE TABLE IF NOT EXISTS whoop_sync_runs (
    id UUID PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    requested_start DATE NOT NULL,
    requested_end DATE NOT NULL,
    status VARCHAR(16) NOT NULL CHECK (status IN ('running', 'success', 'partial', 'failed')),
    endpoint_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    endpoints_succeeded INTEGER NOT NULL DEFAULT 0,
    endpoints_failed INTEGER NOT NULL DEFAULT 0,
    records_total BIGINT NOT NULL DEFAULT 0,
    records_written BIGINT NOT NULL DEFAULT 0,
    errors JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (requested_start <= requested_end)
);
CREATE INDEX IF NOT EXISTS idx_whoop_sync_runs_started_at ON whoop_sync_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_whoop_sync_runs_status ON whoop_sync_runs(status);
