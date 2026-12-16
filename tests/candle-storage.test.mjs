import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';

const read = (file) =>
  readFileSync(new URL('../' + file, import.meta.url), 'utf8');
const update = read('scripts/candle-compression.sql');

test('check the incoming cohort before activation and apply storage only after verification', () => {
  const workflow = read('.github/workflows/deploy.yml');
  const steps = [
    'scripts/check-signal-runtime.mjs',
    '@tradejs/infra/sql/20261215_candles_series_index.sql',
    'up -d --no-deps --force-recreate app',
    'runtime-control verify',
    'scripts/apply-candle-storage.sh "$candle_sql" || rollback_app',
  ];
  let previous = -1;
  for (const step of steps) {
    const index = workflow.indexOf(step);
    assert.ok(index > previous, step);
    previous = index;
  }
});

test('reject unexpected packaged SQL before invoking Docker', () => {
  const result = spawnSync(
    'bash',
    ['scripts/apply-candle-storage.sh', 'package.json'],
    { encoding: 'utf8' },
  );
  assert.equal(result.status, 1);
  assert.match(result.stderr, /Unexpected candle index SQL/);
});

test('apply compression once and preserve retention and operational overrides', async (t) => {
  const image = read('docker-compose.prod.yml').match(
    /image: (timescale\/timescaledb:\S+@sha256:[0-9a-f]{64})/,
  )[1];
  const docker = (args, input) =>
    execFileSync('docker', args, {
      input,
      encoding: 'utf8',
      timeout: 180_000,
    }).trim();
  const id = docker([
    'run',
    '--detach',
    '--rm',
    '--network',
    'none',
    '--platform',
    'linux/amd64',
    '--tmpfs',
    '/var/lib/postgresql/data:rw,size=512m',
    '-e',
    'POSTGRES_USER=app',
    '-e',
    'POSTGRES_DB=app',
    '-e',
    'POSTGRES_PASSWORD=' + randomBytes(20).toString('hex'),
    image,
  ]);
  t.after(() => docker(['stop', '--timeout', '15', id]));
  for (let attempt = 0; attempt < 120; attempt++) {
    if (
      spawnSync('docker', [
        'exec',
        id,
        'sh',
        '-c',
        'test "$(head -1 "$PGDATA/postmaster.pid" 2>/dev/null)" = 1 && pg_isready -U app',
      ]).status === 0
    )
      break;
    await delay(500);
  }
  const query = (sql) =>
    docker(
      [
        'exec',
        '-i',
        id,
        'psql',
        '-XAtq',
        '-U',
        'app',
        '-d',
        'app',
        '-v',
        'ON_ERROR_STOP=1',
        '--single-transaction',
        '-f',
        '-',
      ],
      sql,
    );
  const jobs =
    "FROM timescaledb_information.jobs WHERE hypertable_schema='public' AND hypertable_name='candles'";
  const policy = jobs + " AND proc_name='policy_compression'";
  const state =
    "SELECT scheduled, (config->>'compress_after')::interval, schedule_interval " +
    policy;
  const retention =
    'SELECT job_id, scheduled, config ' +
    jobs +
    " AND proc_name='policy_retention'";
  const pause = 'SELECT alter_job(job_id, scheduled => false) ' + policy;
  query(read('sql/create.sql'));
  const originalRetention = query(retention);
  assert.ok(originalRetention);
  assert.equal(query(state), 't|30 days|12:00:00');
  assert.equal(
    query(
      "SELECT to_regclass('public.candles_provider_symbol_interval_ts_idx')",
    ),
    '',
  );
  query("SELECT remove_compression_policy('candles')");
  query(update);
  assert.equal(query(state), 't|30 days|12:00:00');
  query(pause);
  query(update);
  assert.equal(query(state), 'f|30 days|12:00:00');
  query('DROP TABLE public.tradejs_storage_updates');
  query(update);
  assert.equal(query(state), 't|30 days|12:00:00');
  query(`DROP TABLE public.tradejs_storage_updates;
    SELECT remove_compression_policy('candles');
    SELECT add_compression_policy('candles', INTERVAL '45 days', schedule_interval => INTERVAL '6 hours');`);
  query(pause);
  query(update);
  assert.equal(query(state), 'f|45 days|06:00:00');
  assert.equal(query(retention), originalRetention);
});
