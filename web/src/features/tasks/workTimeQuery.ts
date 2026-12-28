import { businessDateTime } from '../../shared/businessDateTime';
import { workQuery } from './workModel';

/** Task date inputs are tenant wall time; all other query rules remain in workQuery. */
export function businessWorkQuery(
  mine: boolean, status: string, kind: string, target: string,
  start: string, end: string, page: number, timezone: string,
): string {
  const params = new URLSearchParams(workQuery(mine, status, kind, target, '', '', page));
  if (!start && !end) return params.toString();
  const clock = businessDateTime(timezone);
  const from = start ? clock.parse(start) : null;
  const to = end ? clock.parse(end) : null;
  if (from && to && Date.parse(from) >= Date.parse(to)) throw new Error('时间范围不合法。');
  if (from) params.set('from', from);
  if (to) params.set('to', to);
  return params.toString();
}
