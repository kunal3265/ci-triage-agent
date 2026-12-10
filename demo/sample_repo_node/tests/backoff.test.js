'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const {
  BASE_DELAY_MS,
  MAX_DELAY_MS,
  nextDelay,
  totalDelay,
} = require('../src/backoff');

test('the first retry waits the base delay', () => {
  assert.equal(nextDelay(1), BASE_DELAY_MS);
});

test('each retry doubles the previous delay', () => {
  assert.equal(nextDelay(2), 1000);
  assert.equal(nextDelay(3), 2000);
});

test('the delay is capped on a long streak', () => {
  assert.equal(nextDelay(10), MAX_DELAY_MS);
});

test('an attempt below one is refused', () => {
  assert.throws(() => nextDelay(0), RangeError);
});

test('totalDelay sums every wait it would make', () => {
  // 500 + 1000 + 2000. The last delay is not the total of all of them.
  assert.equal(totalDelay(3), 3500);
});
