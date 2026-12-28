import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Dataset } from './Dataset';

type DatasetDetail = components['schemas']['DatasetDetail'];
type Column = components['schemas']['CatalogColumn'];
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: { features: ['df.catalog.view'], timezone: 'Asia/Shanghai' } }),
}));

const firstId = '00000000-0000-4000-8000-000000000100';
const nextId = '00000000-0000-4000-8000-000000000101';
const base: DatasetDetail = {
  id: firstId, kind: 'lake', storage: 'file_snapshot', origin: 'upload',
  space: 'raw', name: 'orders', full_name: 'raw.orders', label: '合成订单',
  description: '普通合成详情', row_meaning: '每行一笔订单', api_only: false,
  source: null, owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成成员' },
  primary_key: [], required_filters: [], row_estimate: null, large_table: false,
  freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false },
  quality_status: 'unknown', schema_drift: null, upstream_deleted: false,
  my_actions: ['discover'], policy_version: null, source_config_version: null,
  created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  columns: [],
};
function column(name: string, index: number): Column {
  return {
    id: '00000000-0000-4000-8000-' + String(index).padStart(12, '0'), name,
    label: '', logical_type: 'string', engine_type: 'VARCHAR', nullable: false,
    semantic_type: null, sensitivity: 'internal', sensitivity_pending: false,
    sensitivity_auto_raised: false, mask_fn: null, description: '', is_system: false,
    suspected_credential: false, deprecated: false, removed: false, my_rule: 'visible',
  };
}
const responses = new Map<string, DatasetDetail>();

beforeEach(() => {
  responses.clear();
  responses.set(firstId, { ...base, columns: [] });
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET') {
      for (const [id, response] of responses) {
        if (path === '/datasets/' + id) return response;
      }
    }
    throw new Error('Unexpected synthetic dataset overview request');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request.mock.calls.every(([method, path]) =>
    method === 'GET' && [...responses.keys()].some(id => path === '/datasets/' + id))).toBe(true);
  vi.unstubAllGlobals();
});

async function mount(): Promise<void> {
  render(<MemoryRouter initialEntries={['/datasets/' + firstId]}>
    <Link to={'/datasets/' + nextId}>下一数据集</Link>
    <Routes><Route path="/datasets/:id" element={<Dataset />} /></Routes>
  </MemoryRouter>);
  await screen.findByRole('heading', { name: 'raw.orders' });
  expect(fake.request).toHaveBeenCalledTimes(1);
  expect(fake.request).toHaveBeenCalledWith(
    'GET', '/datasets/' + firstId, expect.objectContaining({ signal: expect.anything() }),
  );
}
function overviewRow(label: string): HTMLElement {
  const row = screen.getByText(label, { exact: true }).closest('tr');
  if (!row) throw new Error('Synthetic dataset overview row was not rendered');
  return row;
}

it('shows only current returned logical key and required-filter names in their declared order', async () => {
  responses.set(firstId, { ...base,
    primary_key: ['order_id', 'line_no'], required_filters: ['event_date', 'region'],
    row_estimate: 6_000_001, large_table: true,
    columns: [column('order_id', 1), column('line_no', 2), column('event_date', 3), column('region', 4)],
  });
  await mount();
  expect(screen.getByText('大表数据集', { exact: true })).toBeTruthy();
  const key = within(overviewRow('主键（当前返回）'));
  expect(key.getAllByText(/^(order_id|line_no)$/).map(value => value.textContent)).toEqual(['order_id', 'line_no']);
  expect(key.getByText('仅展示本次返回的可见字段，不代表完整主键。')).toBeTruthy();
  const filters = within(overviewRow('必带过滤列（当前返回）'));
  expect(filters.getAllByText(/^(event_date|region)$/).map(value => value.textContent)).toEqual(['event_date', 'region']);
  expect(filters.getByText('查询要求以服务端校验为准。')).toBeTruthy();
  expect(screen.queryByRole('button', { name: '编辑说明' })).toBeNull();
});

it('describes a visibility-projected key as returned metadata rather than a proven complete key', async () => {
  responses.set(firstId, { ...base,
    primary_key: ['order_id'], required_filters: ['event_date'],
    columns: [column('order_id', 1), column('event_date', 2)],
  });
  await mount();
  const key = within(overviewRow('主键（当前返回）'));
  expect(key.getByText('order_id', { exact: true })).toBeTruthy();
  expect(key.getByText('仅展示本次返回的可见字段，不代表完整主键。')).toBeTruthy();
  expect(screen.queryByText('完整主键', { exact: true })).toBeNull();
});

it('keeps empty projected lists explicitly unreturned instead of claiming no keys or restrictions', async () => {
  await mount();
  expect(within(overviewRow('主键（当前返回）')).getByText('未返回可见主键')).toBeTruthy();
  expect(within(overviewRow('必带过滤列（当前返回）')).getByText('未返回可见必带过滤列')).toBeTruthy();
  expect(screen.queryByText('未设置主键')).toBeNull();
  expect(screen.queryByText('无需过滤')).toBeNull();
});

it('shows a large-table notice from the returned flag even when the row estimate is absent', async () => {
  responses.set(firstId, { ...base, large_table: true, row_estimate: null });
  await mount();
  expect(screen.getByText('大表数据集', { exact: true })).toBeTruthy();
  expect(screen.getByText('查询时请注意数据范围，并遵守服务端要求的必带过滤条件。')).toBeTruthy();
  expect(within(overviewRow('预估行数')).getByText('—', { exact: true })).toBeTruthy();
});

it('does not infer a large-table notice from the displayed estimate when the returned flag is false', async () => {
  responses.set(firstId, { ...base, large_table: false, row_estimate: 9_000_000 });
  await mount();
  expect(within(overviewRow('预估行数')).getByText('9000000', { exact: true })).toBeTruthy();
  expect(screen.queryByText('大表数据集', { exact: true })).toBeNull();
});

it('uses only the new detail response after normal navigation to another dataset', async () => {
  responses.set(firstId, { ...base, primary_key: ['order_id'], required_filters: ['event_date'],
    columns: [column('order_id', 1), column('event_date', 2)], large_table: true,
  });
  responses.set(nextId, { ...base, id: nextId, name: 'returns', full_name: 'raw.returns',
    primary_key: ['return_id'], required_filters: [], columns: [column('return_id', 3)],
  });
  await mount();
  fireEvent.click(screen.getByRole('link', { name: '下一数据集' }));
  await screen.findByRole('heading', { name: 'raw.returns' });
  const key = within(overviewRow('主键（当前返回）'));
  expect(key.getByText('return_id', { exact: true })).toBeTruthy();
  expect(key.queryByText('order_id', { exact: true })).toBeNull();
  const filters = within(overviewRow('必带过滤列（当前返回）'));
  expect(filters.getByText('未返回可见必带过滤列')).toBeTruthy();
  expect(filters.queryByText('event_date', { exact: true })).toBeNull();
  expect(screen.queryByText('大表数据集', { exact: true })).toBeNull();
  expect(fake.request).toHaveBeenCalledTimes(2);
  expect(fake.request).toHaveBeenLastCalledWith(
    'GET', '/datasets/' + nextId, expect.objectContaining({ signal: expect.anything() }),
  );
});
