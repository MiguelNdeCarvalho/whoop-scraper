-- Correct body ingestion metadata reconstructed by 0002. PostgreSQL populated the
-- newly added DEFAULT column before 0002's COALESCE, so legacy rows kept migration time.
UPDATE whoop_body_measurement
SET ingested_at = COALESCE(created_at, observed_at, ingested_at)
WHERE raw_payload @> '{"_whoop_scraper_legacy_reconstructed": true}'::jsonb
  AND ingested_at IS DISTINCT FROM COALESCE(created_at, observed_at, ingested_at);
