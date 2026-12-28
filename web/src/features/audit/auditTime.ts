import { businessDateTime } from '../../shared/businessDateTime';
export { inputMinute } from '../../shared/businessDateTime';

const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;

export function auditRange(from: string, to: string, timezone: string): {from: string; to: string} {
  const clock = businessDateTime(timezone);
  const start = clock.parse(from);
  const end = clock.parse(to);
  const span = Date.parse(end) - Date.parse(start);
  if (span <= 0 || span > 31 * DAY) throw new Error('请填写有效时间范围（单次不超过 31 天）。');
  return {from: start, to: end};
}

export function initialAuditRange(timezone: string, now = Date.now()): {from: string; to: string} {
  const clock = businessDateTime(timezone);
  const end = Math.floor(now / MINUTE) * MINUTE;
  return {from: clock.at(end - DAY), to: clock.at(end)};
}
