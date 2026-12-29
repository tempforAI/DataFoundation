// Explicit Vitest setup for the two original FE-U-02 tests only. Do not add to the default config.
import assert from 'node:assert/strict';
import { relative } from 'node:path';
import { beforeEach, expect } from 'vitest';

const suites = new Set(['src/shared/format.test.tsx', 'src/features/sql/ResultValue.test.tsx']);
const hosts = new Map([
  ['UTC', { day: 24, hour: 18, offsetMinutes: 0 }],
  ['Asia/Shanghai', { day: 25, hour: 2, offsetMinutes: -480 }],
]);

beforeEach(() => {
  const testPath = expect.getState().testPath;
  assert.ok(typeof testPath === 'string', 'Expected the current original test file');
  const suite = relative(process.cwd(), testPath);
  assert.ok(suites.has(suite), 'Observer must be active only on the two selected suites');
  const expected = typeof process.env.TZ === 'string' ? hosts.get(process.env.TZ) : undefined;
  assert.ok(expected, 'Expected one of the two independently launched host zones');

  // Observe the actual jsdom realm, not a substitute clock or a tenant formatter.
  const browser = globalThis.window;
  assert.ok(browser && browser.document && browser === browser.window, 'Expected a real jsdom window');
  const zone = new browser.Intl.DateTimeFormat().resolvedOptions().timeZone;
  const instant = new browser.Date('2026-12-24T18:00:00.000Z');
  const fields = { day: instant.getDate(), hour: instant.getHours(), offsetMinutes: instant.getTimezoneOffset() };
  assert.equal(zone, process.env.TZ, 'The jsdom default timezone must match the requested host');
  assert.equal(instant.toISOString(), '2026-12-24T18:00:00.000Z');
  assert.deepEqual(fields, expected, 'The same absolute instant must actually have the expected host-local value');
  console.info('C43_HOST_CONTEXT ' + JSON.stringify({ suite, zone, ...fields }));
});
