import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';

test('operator retries require private authorization and preserve failed history', () => {
  const result = spawnSync('python3', ['-W', 'ignore::ResourceWarning', 'tests/replay-retry.test.py'], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
