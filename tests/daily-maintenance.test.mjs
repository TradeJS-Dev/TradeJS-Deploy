import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';

test('daily maintenance respects Moscow dates and protects recent journals', () => {
  const result = spawnSync('python3', ['-B', 'tests/daily-maintenance.test.py'], {
    cwd: new URL('..', import.meta.url),
    encoding: 'utf8',
    timeout: 15_000,
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
