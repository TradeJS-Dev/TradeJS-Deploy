// Executed on stdin from /app in the incoming image, with networking disabled.
import assert from 'node:assert/strict';
import { createStrategyIndicatorsState } from '@tradejs/core/strategies';

const data = Array.from({ length: 256 }, (_, i) => ({
  timestamp: 1700000000000 + i * 900000,
  open: i + 1,
  close: i + 2,
  high: i + 3,
  low: i + 1,
  volume: 100,
  turnover: (i + 2) * 100,
}));

const readings = ['BACKTEST', 'CRON', 'PARITY'].map((env) => {
  const state = createStrategyIndicatorsState({
    env,
    data: [...data],
    btcData: [...data],
  });
  const reader = state.ensureInitializedWithCurrentBar().snapshot;
  const values = state.latestNumbers('maFast', 2);
  assert.equal(
    state.ensureInitializedWithCurrentBar().snapshot,
    reader,
    'Update the framework cohort before deploying. Expected one snapshot reader per controller.',
  );
  assert.equal(values.length, 2);
  assert.ok(values.every(Number.isFinite));
  return values;
});

assert.deepEqual(readings[0], readings[1]);
assert.deepEqual(readings[0], readings[2]);
