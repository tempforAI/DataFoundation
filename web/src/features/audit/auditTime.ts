// Audit inputs are wall-clock minutes in the tenant zone. Never consult the browser zone.
const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;
const WALL = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/;
const INSTANT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-]\d{2}:\d{2})$/;

function zoneClock(timezone: string): Intl.DateTimeFormat {
  try { return new Intl.DateTimeFormat('en-US', { timeZone: timezone, timeZoneName: 'longOffset', hour: '2-digit' }); }
  catch { throw new Error('无法识别租户业务时区。'); }
}

function offsetAt(clock: Intl.DateTimeFormat, at: number): number {
  const name = clock.formatToParts(at).find(p => p.type === 'timeZoneName')?.value;
  if (name === 'GMT') return 0;
  const match = /^GMT([+-])(\d{2}):(\d{2})$/.exec(name ?? '');
  if (!match) throw new Error('该业务时区的 UTC 偏移无法表示。');
  return (match[1] === '-' ? -1 : 1) * (Number(match[2]) * 60 + Number(match[3]));
}

function wire(clock: Intl.DateTimeFormat, at: number): string {
  const minutes = offsetAt(clock, at);
  const date = new Date(at + minutes * MINUTE).toISOString();
  if (minutes === 0) return date;
  const n = Math.abs(minutes);
  const hh = String(Math.floor(n / 60)).padStart(2, '0');
  const mm = String(n % 60).padStart(2, '0');
  return date.slice(0, -1) + (minutes < 0 ? '-' : '+') + hh + ':' + mm;
}

function stamp(clock: Intl.DateTimeFormat, value: string): string {
  if (INSTANT.test(value)) {
    const at = Date.parse(value);
    const wallText = value.slice(0, 19);
    const wall = Date.parse(wallText + 'Z');
    if (Number.isFinite(at) && Number.isFinite(wall) && new Date(wall).toISOString().slice(0, 19) === wallText)
      return wire(clock, at);
  }
  if (!WALL.test(value)) throw new Error('请填写有效的业务日期和时间。');
  const wall = Date.parse(value + ':00Z');
  if (!Number.isFinite(wall) || new Date(wall).toISOString().slice(0, 16) !== value)
    throw new Error('请填写有效的业务日期和时间。');

  // Enumerate minute-aligned RFC 3339 offsets on submit, not while typing. An overlap
  // has two valid instants and a gap has none. Do not guess from today's offset.
  let found: number | undefined;
  for (let offset = -(24 * 60 - 1); offset < 24 * 60; offset++) {
    const at = wall - offset * MINUTE;
    if (offsetAt(clock, at) !== offset) continue;
    if (found !== undefined) throw new Error('该业务时间对应两个时刻，请选择没有歧义的时间。');
    found = at;
  }
  if (found === undefined) throw new Error('该时间在业务时区中不存在，请重新选择。');
  return wire(clock, found);
}

export function auditRange(from: string, to: string, timezone: string): {from: string; to: string} {
  const clock = zoneClock(timezone);
  const start = stamp(clock, from);
  const end = stamp(clock, to);
  const span = Date.parse(end) - Date.parse(start);
  if (span <= 0 || span > 31 * DAY) throw new Error('请填写有效时间范围（单次不超过 31 天）。');
  return {from: start, to: end};
}

export function initialAuditRange(timezone: string, now = Date.now()): {from: string; to: string} {
  const clock = zoneClock(timezone);
  const end = Math.floor(now / MINUTE) * MINUTE;
  return {from: wire(clock, end - DAY), to: wire(clock, end)};
}

export function inputMinute(value: string | undefined, timezone: string): string {
  if (!value || !INSTANT.test(value)) return value ?? '';
  try { return wire(zoneClock(timezone), Date.parse(value)).slice(0, 16); }
  catch { return ''; }
}
