import { describe, expect, it } from 'vitest';
import { businessTime } from './format';

describe('business time', () => {
  it('uses the supplied business timezone, not browser timezone', () => {
    expect(businessTime('2026-12-24T20:00:03Z', 'Asia/Shanghai', true)).toBe('2026-12-25 04:00:03');
    expect(businessTime('2026-12-24T20:00:03Z', 'UTC')).toBe('2026-12-24 20:00');
    expect(businessTime('invalid', 'UTC')).toBe('—');
    expect(businessTime('2026-12-24T20:00:03Z', 'invalid')).toBe('—');
  });
});
