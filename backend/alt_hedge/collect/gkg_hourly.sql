-- Pilot: 2026-11-23 07:00 through 2026-11-30 07:00 KST (exclusive).
-- Full backfill: change the batch bounds to 2021-11-29 22:00:00+00 and
-- 2026-11-29 22:00:00+00. Change the first partition bound to 2021-11-29.
WITH bounds AS (
  SELECT
    TIMESTAMP('2026-11-22 22:00:00+00') /*:start_utc*/ AS start_utc,
    TIMESTAMP('2026-11-29 22:00:00+00') /*:end_utc*/ AS end_utc
), source AS (
  SELECT
    SAFE.PARSE_TIMESTAMP('%Y%m%d%H%M%S', SUBSTR(GKGRECORDID, 1, 14), 'UTC') AS batch_ts,
    GKGRECORDID AS record_id,
    TRIM(DocumentIdentifier) AS url,
    REGEXP_CONTAINS(COALESCE(V2Organizations, ''),
      r'(?i)(?:^|;)\s*samsung electronics\s*(?:,\d+)?(?:;|$)') AS is_match,
    SAFE_CAST(SPLIT(V2Tone, ',')[SAFE_OFFSET(0)] AS FLOAT64) AS article_tone
  FROM `gdelt-bq.gdeltv2.gkg_partitioned`
  WHERE _PARTITIONTIME >= TIMESTAMP('2026-11-22') /*:partition_start*/
    AND _PARTITIONTIME < TIMESTAMP('2026-12-01') /*:partition_end*/
    AND SourceCollectionIdentifier = 1
    AND TRIM(DocumentIdentifier) <> ''
), articles AS (
  SELECT TIMESTAMP_TRUNC(batch_ts, HOUR) AS ts_utc, source.*
  FROM source CROSS JOIN bounds
  WHERE batch_ts >= start_utc AND batch_ts < end_utc
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY TIMESTAMP_TRUNC(batch_ts, HOUR), url
    ORDER BY batch_ts, record_id
  ) = 1
), hourly AS (
  SELECT
    ts_utc,
    COUNTIF(is_match) AS count,
    COUNT(*) AS norm,
    AVG(IF(is_match, article_tone, NULL)) AS tone,
    COUNTIF(is_match AND article_tone IS NOT NULL) AS tone_count,
    COUNT(DISTINCT batch_ts) AS batches_present,
    COUNTIF(SUBSTR(record_id, 15, 2) = '-T') AS translated_count
  FROM articles
  GROUP BY ts_utc
)
SELECT
  FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%SZ', hour_utc, 'UTC') AS ts_utc,
  hourly.count, hourly.norm, hourly.tone,
  COALESCE(hourly.tone_count, 0) AS tone_count,
  COALESCE(hourly.batches_present, 0) AS batches_present,
  COALESCE(hourly.translated_count, 0) AS translated_count
FROM bounds
CROSS JOIN UNNEST(GENERATE_TIMESTAMP_ARRAY(
  start_utc, TIMESTAMP_SUB(end_utc, INTERVAL 1 HOUR), INTERVAL 1 HOUR
)) AS hour_utc
LEFT JOIN hourly ON hourly.ts_utc = hour_utc
ORDER BY hour_utc;
