-- =====================================================================
-- FIX: environmental_measurements.gateway_id  (column + foreign key + index)
-- PostgreSQL 16 + TimescaleDB — run ONCE on the existing VM database.
--
-- Why: db-schema.sql creates
--     idx_measurements_gateway_time ON environmental_measurements (gateway_id, ...)
-- but the table definition has no gateway_id column, so on the VM that
-- statement failed ("column gateway_id does not exist") and the column,
-- its foreign key to gateways and the index are missing. The ingestion
-- service writes gateway_id on every insert, so ingestion fails until this
-- is applied.
--
-- What it does (no rows are deleted, existing values are kept):
--   1. adds environmental_measurements.gateway_id BIGINT (NULL for old rows)
--   2. adds FOREIGN KEY (gateway_id) REFERENCES gateways(id) ON DELETE SET NULL
--   3. creates idx_measurements_gateway_time (gateway_id, measured_at DESC)
--   4. back-fills gateway_id of existing rows from their ingest event
--   5. prints a verification summary
-- Safe to run more than once. Everything runs in one transaction: on any
-- error nothing is changed.
--
-- Run as the owner of smartcity (or a superuser), after a backup:
--   pg_dump -h <DB_HOST> -U <DB_ADMIN_USER> -d <DB_NAME> -n smartcity -Fc -f smart_city_before_fix.dump
--   psql    -h <DB_HOST> -U <DB_ADMIN_USER> -d <DB_NAME> -v ON_ERROR_STOP=1 -f sql/fix-gateway-id.sql
-- =====================================================================

\set ON_ERROR_STOP on

BEGIN;

-- Fail fast instead of queueing behind long-running ingestion transactions.
SET LOCAL lock_timeout = '15s';

-- 0. Preconditions -----------------------------------------------------
DO $$
BEGIN
    IF to_regclass('smartcity.environmental_measurements') IS NULL THEN
        RAISE EXCEPTION 'smartcity.environmental_measurements does not exist — run the schema first';
    END IF;
    IF to_regclass('smartcity.gateways') IS NULL THEN
        RAISE EXCEPTION 'smartcity.gateways does not exist — run the schema first';
    END IF;
END $$;

-- 1. Column ---------------------------------------------------------------
ALTER TABLE smartcity.environmental_measurements
    ADD COLUMN IF NOT EXISTS gateway_id BIGINT;

-- 2. Foreign key -------------------------------------------------------------
-- Checked by definition (column -> gateways), not only by name, so an
-- equivalent constraint created by hand under another name is not duplicated.
DO $$
DECLARE
    col smallint;
BEGIN
    SELECT attnum INTO col
    FROM pg_attribute
    WHERE attrelid = 'smartcity.environmental_measurements'::regclass
      AND attname = 'gateway_id' AND NOT attisdropped;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid  = 'smartcity.environmental_measurements'::regclass
          AND confrelid = 'smartcity.gateways'::regclass
          AND contype   = 'f'
          AND conkey    = ARRAY[col]
    ) THEN
        -- Old rows have gateway_id = NULL, so validation is instantaneous.
        ALTER TABLE smartcity.environmental_measurements
            ADD CONSTRAINT environmental_measurements_gateway_id_fkey
            FOREIGN KEY (gateway_id)
            REFERENCES smartcity.gateways (id)
            ON DELETE SET NULL;
        RAISE NOTICE 'added foreign key environmental_measurements_gateway_id_fkey';
    ELSE
        RAISE NOTICE 'foreign key on gateway_id already present';
    END IF;
END $$;

-- 3. Index (the statement that failed in the original schema) --------------
CREATE INDEX IF NOT EXISTS idx_measurements_gateway_time
    ON smartcity.environmental_measurements (gateway_id, measured_at DESC);

-- 4. Back-fill from the raw ingest events (LoRaWAN / gateway payloads) ------
-- Raspberry Pi HTTP readings carry no gateway, so for them this is a no-op.
UPDATE smartcity.environmental_measurements m
SET    gateway_id = e.gateway_id
FROM   smartcity.ingest_events e
WHERE  m.ingest_id = e.id
  AND  m.gateway_id IS NULL
  AND  e.gateway_id IS NOT NULL;

COMMIT;

-- 5. Verification ------------------------------------------------------------
SELECT
    (SELECT count(*) FROM information_schema.columns
      WHERE table_schema = 'smartcity'
        AND table_name   = 'environmental_measurements'
        AND column_name  = 'gateway_id')                                   AS gateway_id_column,
    (SELECT string_agg(conname, ', ') FROM pg_constraint
      WHERE conrelid  = 'smartcity.environmental_measurements'::regclass
        AND confrelid = 'smartcity.gateways'::regclass)            AS gateway_foreign_key,
    (SELECT count(*) FROM pg_indexes
      WHERE schemaname = 'smartcity'
        AND indexname  = 'idx_measurements_gateway_time')                  AS gateway_index,
    (SELECT count(*) FROM smartcity.environmental_measurements
      WHERE gateway_id IS NOT NULL)                                        AS rows_with_gateway;
-- Expected: gateway_id_column = 1, gateway_foreign_key = environmental_measurements_gateway_id_fkey,
--           gateway_index = 1.
