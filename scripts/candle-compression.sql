-- Apply once per database. Preserve later maintenance pauses and custom cutoffs.
CREATE TABLE IF NOT EXISTS public.tradejs_storage_updates (
  name text PRIMARY KEY,
  applied_at timestamptz NOT NULL DEFAULT now()
);

DO $compression$
DECLARE
  policy record;
BEGIN
  INSERT INTO public.tradejs_storage_updates (name) VALUES ('candles-compression-20261216')
    ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM timescaledb_information.hypertables
     WHERE hypertable_schema = 'public' AND hypertable_name = 'candles'
       AND compression_enabled
  ) THEN
    RAISE EXCEPTION 'Expected public.candles with compression enabled';
  END IF;

  SELECT job_id, scheduled, config INTO policy
    FROM timescaledb_information.jobs
   WHERE hypertable_schema = 'public' AND hypertable_name = 'candles'
     AND proc_name = 'policy_compression';

  IF NOT FOUND THEN
    PERFORM add_compression_policy('public.candles', INTERVAL '30 days',
                                  schedule_interval => INTERVAL '12 hours');
  ELSIF NOT policy.scheduled AND (policy.config->>'compress_after')::interval = INTERVAL '30 days' THEN
    PERFORM alter_job(policy.job_id, scheduled => true);
  END IF;
END
$compression$;
