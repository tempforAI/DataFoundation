import { businessWorkQuery } from './workTimeQuery';
import { KIND, STATUS, validId } from './workModel';

export type MineTaskFilters = {
  status: string;
  kind: string;
  target: string;
  start: string;
  end: string;
};
export type MineTaskRoute =
  | { ok: true; filters: MineTaskFilters; page: number; selectedId: string | null; query: string }
  | { ok: false; message: string };

const KEYS = new Set(['mine', 'status', 'kind', 'target_id', 'from', 'to', 'page', 'job']);
const INSTANT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-]\d{2}:\d{2})$/;
export const MINE_TASK_URL_ERROR = '任务链接筛选无效，请修改筛选后查询或清除链接筛选。';

function uuid(value: string): boolean {
  return value.length === 36 && validId(value);
}
function pageNumber(value: number): boolean {
  return Number.isInteger(value) && value >= 1 && value <= 3334;
}
function queryFor(filters: MineTaskFilters, page: number, timezone: string): string {
  if (!pageNumber(page)) throw new Error('任务页码无效。');
  if (filters.status && !Object.hasOwn(STATUS, filters.status)
    || filters.kind && !Object.hasOwn(KIND, filters.kind))
    throw new Error('任务筛选无效。');
  if (filters.target && !uuid(filters.target)) throw new Error('对象编号必须为 UUID。');
  for (const value of [filters.start, filters.end]) {
    if (value && INSTANT.exec(value)?.[0] !== value) throw new Error('时间范围不合法。');
  }
  const query = new URLSearchParams(businessWorkQuery(
    true, filters.status, filters.kind, filters.target, filters.start, filters.end, page, timezone,
  ));
  // Preserve an unedited URL instant, including its explicit business-zone offset.
  if (filters.start) query.set('from', filters.start);
  if (filters.end) query.set('to', filters.end);
  return query.toString();
}

export function readMineTaskUrl(params: URLSearchParams, timezone: string): MineTaskRoute {
  try {
    for (const key of params.keys()) {
      if (!KEYS.has(key) || params.getAll(key).length !== 1 || params.get(key) === '')
        throw new Error(MINE_TASK_URL_ERROR);
    }
    if (params.has('mine') && params.get('mine') !== 'true') throw new Error(MINE_TASK_URL_ERROR);
    const pageText = params.get('page');
    if (pageText !== null && /^[1-9]\d{0,3}$/.exec(pageText)?.[0] !== pageText)
      throw new Error(MINE_TASK_URL_ERROR);
    const page = pageText === null ? 1 : Number(pageText);
    if (!pageNumber(page)) throw new Error(MINE_TASK_URL_ERROR);
    const selectedId = params.get('job');
    if (selectedId !== null && !uuid(selectedId)) throw new Error(MINE_TASK_URL_ERROR);
    const filters = {
      status: params.get('status') ?? '',
      kind: params.get('kind') ?? '',
      target: params.get('target_id') ?? '',
      start: params.get('from') ?? '',
      end: params.get('to') ?? '',
    };
    return { ok: true, filters, page, selectedId, query: queryFor(filters, page, timezone) };
  } catch {
    return { ok: false, message: MINE_TASK_URL_ERROR };
  }
}

export function mineTaskParams(
  filters: MineTaskFilters, page: number, selectedId: string | null, timezone: string,
): URLSearchParams {
  queryFor(filters, page, timezone);
  if (selectedId !== null && !uuid(selectedId)) throw new Error(MINE_TASK_URL_ERROR);
  const params = new URLSearchParams();
  if (filters.status) params.set('status', filters.status);
  if (filters.kind) params.set('kind', filters.kind);
  if (filters.target) params.set('target_id', filters.target);
  if (filters.start) params.set('from', filters.start);
  if (filters.end) params.set('to', filters.end);
  if (page !== 1) params.set('page', String(page));
  if (selectedId !== null) params.set('job', selectedId);
  return params;
}
