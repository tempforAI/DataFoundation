import { cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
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

const datasetId = '00000000-0000-4000-8000-000000000100';
const base: DatasetDetail = {
  id: datasetId, kind: 'lake', storage: 'file_snapshot', origin: 'upload',
  space: 'raw', name: 'orders', full_name: 'raw.orders', label: '合成订单',
  description: '普通合成字段目录', row_meaning: '每行一笔订单', api_only: false,
  source: null, owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成成员' },
  primary_key: [], required_filters: [], row_estimate: null, large_table: false,
  freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false },
  quality_status: 'unknown', schema_drift: null, upstream_deleted: false,
  my_actions: ['discover', 'query'], policy_version: null, source_config_version: null,
  created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  columns: [],
};
function column(name: string, index: number, values: Partial<Column>): Column {
  return {
    id: '00000000-0000-4000-8000-' + String(index).padStart(12, '0'), name,
    label: '', logical_type: 'string', engine_type: 'VARCHAR', nullable: true,
    semantic_type: null, sensitivity: 'internal', sensitivity_pending: false,
    sensitivity_auto_raised: false, mask_fn: null, description: '', is_system: false,
    suspected_credential: false, deprecated: false, removed: false, my_rule: 'visible',
    ...values,
  };
}
let response: DatasetDetail;

beforeEach(() => {
  response = { ...base, columns: [] };
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET' && path === '/datasets/' + datasetId) return response;
    throw new Error('Unexpected synthetic dataset read');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && path === '/datasets/' + datasetId)).toBe(true);
  vi.unstubAllGlobals();
});

async function mount(): Promise<void> {
  render(<MemoryRouter initialEntries={['/datasets/' + datasetId]}>
    <Routes><Route path="/datasets/:id" element={<Dataset />} /></Routes>
  </MemoryRouter>);
  await screen.findByRole('heading', { name: 'raw.orders' });
  expect(fake.request).toHaveBeenCalledWith(
    'GET', '/datasets/' + datasetId, expect.objectContaining({ signal: expect.anything() }),
  );
}
function fieldTable(): HTMLElement {
  const table = screen.getAllByRole('table').find(value =>
    within(value).queryByRole('columnheader', { name: '字段', exact: true }));
  if (!table) throw new Error('Synthetic dataset field table was not rendered');
  return table;
}
function fieldRow(name: string): HTMLElement {
  const row = within(fieldTable()).getByRole('cell', { name, exact: true }).closest('tr');
  if (!row) throw new Error('Synthetic dataset field row was not rendered');
  return row;
}

it('shows the returned column dictionary and actual current masking metadata', async () => {
  response = { ...base, columns: [
    column('amount', 1, {
      label: '销售金额', logical_type: 'decimal(7,3)', engine_type: 'DECIMAL(7,3)',
      nullable: false, semantic_type: 'money', description: '已登记的合成金额说明',
    }),
    column('phone', 2, {
      label: '联系手机', semantic_type: 'phone', sensitivity: 'masked',
      mask_fn: 'mask_phone', my_rule: 'mask', description: '仅展示返回的字段元数据',
    }),
    column('category', 3, {
      label: '订单类别', semantic_type: 'category', sensitivity: 'public',
      description: '普通业务分类',
    }),
    column('pending_value', 4, {
      label: '待识别字段', logical_type: 'unknown', engine_type: 'UNKNOWN',
      semantic_type: 'file', sensitivity: 'masked', sensitivity_pending: true,
      mask_fn: 'mask_null', my_rule: 'mask',
    }),
  ] };
  await mount();
  expect(screen.getByRole('heading', { name: '字段（当前返回 4 列）' })).toBeTruthy();
  for (const name of ['中文名', '业务类型', '当前脱敏方式']) {
    expect(within(fieldTable()).getByRole('columnheader', { name, exact: true })).toBeTruthy();
  }
  const amount = fieldRow('amount');
  expect(within(amount).getByText('销售金额')).toBeTruthy();
  expect(within(amount).getByText('decimal(7,3)')).toBeTruthy();
  expect(within(amount).getByText('金额', { exact: true })).toBeTruthy();
  expect(within(amount).getByText('已登记的合成金额说明')).toBeTruthy();
  const phone = fieldRow('phone');
  expect(within(phone).getByText('联系手机')).toBeTruthy();
  expect(within(phone).getByText('手机号', { exact: true })).toBeTruthy();
  expect(within(phone).getByText('脱敏', { exact: true })).toBeTruthy();
  expect(within(phone).getByText('手机号脱敏')).toBeTruthy();
  expect(within(fieldRow('category')).getByText('类别', { exact: true })).toBeTruthy();
  const pending = fieldRow('pending_value');
  expect(within(pending).getByText('类型未识别')).toBeTruthy();
  expect(within(pending).getByText('待确认')).toBeTruthy();
  expect(within(pending).getByText('置空脱敏')).toBeTruthy();
});

it('keeps missing labels and classifications unfilled while reporting the returned mask rule', async () => {
  response = { ...base, columns: [
    column('notes', 1, { my_rule: 'mask' }),
  ] };
  await mount();
  expect(screen.getByRole('heading', { name: '字段（当前返回 1 列）' })).toBeTruthy();
  const notes = fieldRow('notes');
  expect(within(notes).getAllByText('—')).toHaveLength(2);
  expect(within(notes).getByText('string', { exact: true })).toBeTruthy();
  expect(within(notes).getByText('脱敏', { exact: true })).toBeTruthy();
  expect(within(notes).getByText('已脱敏', { exact: true })).toBeTruthy();
});
