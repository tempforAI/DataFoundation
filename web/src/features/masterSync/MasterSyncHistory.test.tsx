import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { MasterSyncDetail } from './MasterSync';
import type { Mapping, Run } from './model';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: {
    features: ['df.master_sync.manage'], timezone: 'Asia/Shanghai',
    deployment: { tier: 1, worker: true },
  } }),
  useUnsaved: () => undefined,
}));

const ID = '00000000-0000-4000-8000-000000000001';
const DS = '00000000-0000-4000-8000-000000000002';
const OWNER = '00000000-0000-4000-8000-000000000003';
const NOW = '2026-12-25T00:00:00Z';
const RUNS = '/master-syncs/' + ID + '/runs?limit=30&offset=';
const mapping: Mapping = {
  id: ID, key: 'assets', name: '资产同步', source_dataset_id: DS, object_type: 'asset',
  identity: { mode: 'identity', parts: [{ property: 'code', column: 'asset_code' }] },
  fields: [], filter: '', schedule: { type: 'manual' }, delete_policy: { mode: 'none' },
  batch_size: 500, enabled: true, owner_id: OWNER, created_by: OWNER,
  created_at: '2026-11-01T00:00:00Z', updated_at: '2026-11-01T00:00:00Z',
  state: 'ok', invalid_reason: null, last_run: null,
};
function uuid(n: number): string {
  return '00000000-0000-4000-8000-' + String(n).padStart(12, '0');
}
const completed: Run = {
  id: uuid(100), master_sync_id: ID, trigger: 'schedule', full_reconcile: false,
  status: 'succeeded', source_rows: 16, invalid_rows: 0, duplicate_rows: 0,
  unchanged_skipped: 4, sent: 12, created: 3, updated: 5, unchanged_by_target: 4,
  failed: 0, missing_in_source: 2, marked_deleted: 0, problems_count: 0,
  job_id: uuid(200), requested_by: null, created_at: NOW,
  started_at: '2026-12-25T00:01:00Z', finished_at: '2026-12-25T00:10:00Z',
  error_code: '', error_message: '',
};

beforeEach(() => {
  fake.request.mockReset();
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
function mount(current: Mapping, pages: Record<string, components['schemas']['RunList']>): void {
  fake.request.mockImplementation(async (method, path) => {
    expect(method).toBe('GET');
    if (path === '/master-syncs/capabilities') {
      return { manual: true, cron: true, min_interval_seconds: 120 };
    }
    if (path === '/master-syncs/' + ID) return current;
    if (Object.hasOwn(pages, path)) return pages[path];
    throw new Error('Unexpected ordinary history request');
  });
  render(<MemoryRouter initialEntries={['/master-sync/' + ID]}>
    <Routes><Route path="/master-sync/:id" element={<MasterSyncDetail />} /></Routes>
  </MemoryRouter>);
}
function table(): HTMLElement {
  const value = screen.getAllByRole('table').find(
    node => within(node).queryByRole('columnheader', { name: '开始' }),
  );
  if (!value) throw new Error('History table is not rendered');
  return value;
}
function rowAtCell(name: string): HTMLElement {
  const row = within(table()).getByRole('cell', { name }).closest('tr');
  if (!row) throw new Error('History row is not rendered');
  return row;
}
function assertFields(row: HTMLElement, expected: Record<string, string>): void {
  const head = within(table()).getAllByRole('columnheader');
  const cells = within(row).getAllByRole('cell');
  for (const [name, value] of Object.entries(expected)) {
    const column = within(table()).getByRole('columnheader', { name });
    expect(cells[head.indexOf(column)]?.textContent).toBe(value);
  }
}
function assertGets(paths: string[]): void {
  const calls = fake.request.mock.calls;
  expect(calls.every(([method]) => method === 'GET')).toBe(true);
  expect([...new Set(calls.map(([, path]) => path))].sort()).toEqual(paths.slice().sort());
}

it('shows all returned ordinary run counters and business time without recomputing them', async () => {
  mount({
    ...mapping, schedule: { type: 'cron', cron: '0 8 * * *', timezone: 'Asia/Shanghai' },
    last_run: completed,
  }, { [RUNS + '0']: { items: [completed], total: 1 } });
  await screen.findByRole('cell', { name: '2026-12-25 08:01' });
  assertFields(rowAtCell('2026-12-25 08:01'), {
    开始: '2026-12-25 08:01', 完成: '2026-12-25 08:10',
    触发方式: '周期', 运行类型: '普通同步', 状态: 'succeeded',
    源行数: '16', 发送: '12', '创建 / 更新': '3 / 5',
    源端跳过未变: '4', 目标判定未变: '4', 来源缺失: '2', 已标记删除: '0',
    '无效 / 重复 / 失败': '0 / 0 / 0', 错误: '—', 问题清单: '—',
  });
  assertGets(['/master-syncs/capabilities', '/master-syncs/' + ID, RUNS + '0']);
});

it('keeps an unfinished run and older reconciliation history on their returned pages', async () => {
  const queued: Run = {
    ...completed, id: uuid(500), job_id: uuid(600), trigger: 'manual', status: 'queued',
    requested_by: OWNER,
    full_reconcile: true, created_at: '2026-12-26T00:00:00Z', started_at: null,
    finished_at: null, source_rows: 0, unchanged_skipped: 0, sent: 0, created: 0,
    updated: 0, unchanged_by_target: 0, missing_in_source: 0,
  };
  const historical: Run[] = Array.from({ length: 30 }, (_, i) => {
    const time = Date.UTC(2026, 11, 25 - i, 1);
    return {
      ...completed, id: uuid(1000 + i), job_id: uuid(2000 + i),
      trigger: 'manual', requested_by: OWNER, created_at: new Date(time).toISOString(),
      started_at: new Date(time).toISOString(), finished_at: new Date(time + 60_000).toISOString(),
      ...(i === 29 ? { full_reconcile: true, unchanged_skipped: 0, sent: 16,
        unchanged_by_target: 8 } : {}),
    };
  });
  mount({ ...mapping, last_run: queued }, {
    [RUNS + '0']: { items: [queued, ...historical.slice(0, 29)], total: 31 },
    [RUNS + '30']: { items: historical.slice(29), total: 31 },
  });
  await screen.findByRole('cell', { name: 'queued' });
  assertFields(rowAtCell('queued'), {
    开始: '—', 完成: '—', 触发方式: '手动', 运行类型: '完整对账', 状态: 'queued',
    源行数: '0', 源端跳过未变: '0', 已标记删除: '0',
  });
  expect(within(table()).getAllByRole('row')).toHaveLength(31);
  fireEvent.click(screen.getByTitle('2'));
  await screen.findByRole('cell', { name: '2026-11-26 09:00' });
  assertFields(rowAtCell('2026-11-26 09:00'), {
    开始: '2026-11-26 09:00', 完成: '2026-11-26 09:01', 触发方式: '手动',
    运行类型: '完整对账', 状态: 'succeeded', 源行数: '16', 发送: '16',
    源端跳过未变: '0', 目标判定未变: '8', 来源缺失: '2', 已标记删除: '0',
  });
  expect(within(table()).getAllByRole('row')).toHaveLength(2);
  assertGets(['/master-syncs/capabilities', '/master-syncs/' + ID, RUNS + '0', RUNS + '30']);
});
