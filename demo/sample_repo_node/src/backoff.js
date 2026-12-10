'use strict';

const BASE_DELAY_MS = 500;
const MAX_DELAY_MS = 8000;

/**
 * Delay before a single retry, doubling from the base delay and capped.
 * Attempt 1 waits BASE_DELAY_MS, attempt 2 waits twice that, and so on.
 */
function nextDelay(attempt) {
  if (!Number.isInteger(attempt) || attempt < 1) {
    throw new RangeError('attempt must be a positive integer');
  }
  return Math.min(BASE_DELAY_MS * 2 ** (attempt - 1), MAX_DELAY_MS);
}

/** Total time a client waits across `retries` retries. */
function totalDelay(retries) {
  return nextDelay(retries) * retries;
}

module.exports = { BASE_DELAY_MS, MAX_DELAY_MS, nextDelay, totalDelay };
