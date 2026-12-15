import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const backupScript = path.join(root, 'scripts/redis-backup.sh');
const cleanupScript = path.join(
  root,
  'scripts/cleanup-legacy-runtime-redis.sh',
);
const image = 'ghcr.io/tradejs-dev/tradejs-redis-stack:4029b3b618010c6b2ba65071ddc15ad6c246fa0e';

// The immutable production Redis image is built for amd64. Docker Desktop
// emulates it on ARM hosts; propagate the same platform to backup/restore drills.
const dockerEnv = { ...process.env, DOCKER_DEFAULT_PLATFORM: 'linux/amd64' };

const run = (command, args, options = {}) => {
  const result = spawnSync(command, args, {
    cwd: root,
    encoding: 'utf8',
    env: dockerEnv,
    timeout: 120_000,
    ...options,
  });
  if (result.status !== 0) {
    throw new Error(
      `${command} ${args.join(' ')} failed\n${result.error ?? ''}\n${result.stdout}\n${result.stderr}`,
    );
  }
  return result.stdout.trim();
};

const waitForRedis = async (container) => {
  for (let attempt = 0; attempt < 120; attempt += 1) {
    const result = spawnSync('docker', [
      'exec',
      container,
      'redis-cli',
      'ping',
    ], { encoding: 'utf8' });
    if (result.status === 0 && result.stdout.includes('PONG')) return;
    await delay(250);
  }
  throw new Error(`Redis ${container} did not become ready`);
};

test('rejects removed persistence migration arguments', () => {
  const result = spawnSync('bash', [backupScript, '--prepare-volume'], {
    cwd: root,
    encoding: 'utf8',
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /Unsupported redis-backup argument/);
});

test('rejects invalid backup retention before touching Docker or backups', () => {
  for (const retention of ['0', '-1', '7.5', 'invalid']) {
    const result = spawnSync('bash', [backupScript], {
      cwd: root,
      env: { ...process.env, REDIS_BACKUP_RETENTION_DAYS: retention },
      encoding: 'utf8',
    });
    assert.equal(result.status, 1);
    assert.match(result.stderr, /retention must be a positive number of days/);
  }
});

test('preserves current runtime state and removes only legacy config keys', { timeout: 600_000 }, async (t) => {
  if (spawnSync('docker', ['info'], { stdio: 'ignore' }).status !== 0) {
    t.skip('Docker is unavailable');
    return;
  }

  // Pull separately so a first run shows download progress instead of hanging
  // inside spawnSync. Bound registry/network failures before creating fixtures.
  const cachedImage = spawnSync('docker', ['image', 'inspect', image, '--format', '{{.Architecture}}'], {
    encoding: 'utf8',
    timeout: 10_000,
  });
  if (cachedImage.status !== 0 || cachedImage.stdout.trim() !== 'amd64') {
    await new Promise((resolve, reject) => {
      const child = spawn('docker', ['pull', '--platform', 'linux/amd64', image], {
        env: dockerEnv,
        stdio: 'inherit',
        timeout: 300_000,
      });
      child.on('error', reject);
      child.on('exit', (code, signal) =>
        code === 0 ? resolve() : reject(new Error(`Redis image pull failed: ${signal ?? code}`)),
      );
    });
  }

  const suffix = `${process.pid}-${Date.now()}`;
  const container = `tradejs-redis-test-${suffix}`;
  const volume = `tradejs-redis-test-${suffix}`;
  const backupDir = fs.mkdtempSync(
    path.join(os.tmpdir(), 'tradejs-redis-backup-'),
  );
  t.after(() => {
    spawnSync('docker', ['rm', '-f', container], { stdio: 'ignore' });
    spawnSync('docker', ['volume', 'rm', '-f', volume], { stdio: 'ignore' });
    fs.rmSync(backupDir, { recursive: true, force: true });
  });

  run('docker', ['volume', 'create', volume]);
  const startRedis = () =>
    run('docker', [
      'run',
      '-d',
      '--name',
      container,
      '-v',
      `${volume}:/data`,
      image,
      'redis-stack-server',
      '--dir',
      '/data',
      '--dbfilename',
      'dump.rdb',
      '--appendonly',
      'yes',
      '--appendfsync',
      'everysec',
    ]);

  startRedis();
  await waitForRedis(container);
  const legacyReleaseKey = 'users:root:strategies:DoubleTap:releases:2';
  const legacyDeploymentKey =
    'users:root:runtime:deployments:doubletap-forward';
  const accountKey = 'users:root:trading-accounts:bybit-default';
  const controlsKey = 'users:root:runtime:controls';
  const heartbeatKey = 'users:root:runtime:deployments:production:heartbeat';
  run('docker', [
    'exec',
    container,
    'redis-cli',
    'JSON.SET',
    legacyReleaseKey,
    '$',
    JSON.stringify({ releaseVersion: 2 }),
  ]);
  run('docker', [
    'exec',
    container,
    'redis-cli',
    'JSON.SET',
    legacyDeploymentKey,
    '$',
    JSON.stringify({
      id: 'doubletap-forward',
    }),
  ]);
  run('docker', [
    'exec',
    container,
    'redis-cli',
    'JSON.SET',
    accountKey,
    '$',
    JSON.stringify({ id: 'bybit-default', provider: 'bybit' }),
  ]);
  run('docker', [
    'exec',
    container,
    'redis-cli',
    'JSON.SET',
    controlsKey,
    '$',
    JSON.stringify({
      schema: 'tradejs-runtime-controls/v1',
      deployments: {},
    }),
  ]);
  run('docker', [
    'exec',
    container,
    'redis-cli',
    'JSON.SET',
    heartbeatKey,
    '$',
    JSON.stringify({ deploymentId: 'production', status: 'healthy' }),
  ]);

  const retentionFixtures = [
    ['dump-expired.rdb', 7.5],
    ['dump-expired.rdb.sha256', 7.5],
    ['dump-expired.rdb.meta.json', 7.5],
    ['dump-recent.rdb', 6.5],
    ['unrelated.rdb', 30],
  ];
  for (const [name, ageDays] of retentionFixtures) {
    const fixture = path.join(backupDir, name);
    fs.writeFileSync(fixture, 'retention fixture');
    const timestamp = new Date(Date.now() - ageDays * 86400000);
    fs.utimesSync(fixture, timestamp, timestamp);
  }

  await new Promise((resolve, reject) => {
    const child = spawn('bash', [backupScript, '--verify'], {
      cwd: root,
      env: {
        ...dockerEnv,
        REDIS_CONTAINER: container,
        REDIS_BACKUP_RETENTION_DAYS: '7',
        REDIS_BACKUP_DIR: backupDir,
        REDIS_RESTORE_WAIT_ATTEMPTS: '120',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
      timeout: 180_000,
    });
    let output = '';
    child.stdout.on('data', (chunk) => {
      output += chunk;
    });
    child.stderr.on('data', (chunk) => {
      output += chunk;
    });
    child.on('error', reject);
    child.on('exit', (code) =>
      code === 0 ? resolve() : reject(new Error(output)),
    );
  });
  for (const [name, ageDays] of retentionFixtures) {
    assert.equal(fs.existsSync(path.join(backupDir, name)), ageDays < 7 || name === 'unrelated.rdb');
  }
  assert.equal(
    fs.readdirSync(backupDir).filter((name) => name.endsWith('.rdb')).length,
    3,
  );

  run('docker', ['rm', '-f', container]);
  startRedis();
  await waitForRedis(container);

  for (const key of [
    legacyReleaseKey,
    legacyDeploymentKey,
    accountKey,
    controlsKey,
    heartbeatKey,
  ]) {
    assert.equal(
      run('docker', ['exec', container, 'redis-cli', '--raw', 'EXISTS', key]),
      '1',
    );
  }

  const dryRun = run('bash', [
    cleanupScript,
    '--user',
    'root',
    '--redis-container',
    container,
  ]);
  assert.match(dryRun, /Dry run only; no keys deleted/);
  assert.equal(
    run('docker', [
      'exec',
      container,
      'redis-cli',
      '--raw',
      'EXISTS',
      legacyReleaseKey,
    ]),
    '1',
  );

  run(
    'bash',
    [
      cleanupScript,
      '--apply',
      '--user',
      'root',
      '--redis-container',
      container,
    ],
    {
      env: {
        ...dockerEnv,
        TRADEJS_CONFIRM_LEGACY_RUNTIME_CLEANUP:
          'DELETE_LEGACY_RUNTIME_KEYS',
      },
    },
  );

  for (const key of [legacyReleaseKey, legacyDeploymentKey]) {
    assert.equal(
      run('docker', [
        'exec',
        container,
        'redis-cli',
        '--raw',
        'EXISTS',
        key,
      ]),
      '0',
    );
  }
  for (const key of [accountKey, controlsKey, heartbeatKey]) {
    assert.equal(
      run('docker', [
        'exec',
        container,
        'redis-cli',
        '--raw',
        'EXISTS',
        key,
      ]),
      '1',
    );
  }
});
