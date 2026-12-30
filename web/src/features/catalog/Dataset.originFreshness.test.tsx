import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Dataset } from './Dataset';

type DatasetDetail = components['schemas']['DatasetDetail'];
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: { signal?: AbortSignal }) => Promise<unknown>>(),
  network: vi.fn(),
  timezone: 'Asia/Shanghai' as unknown,
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: {
    features: ['df.catalog.view'], timezone: fake.timezone,
    tenant: { id: '00000000-0000-4000-8000-000000000900' },
    user: { id: '00000000-0000-4000-8000-000000000901' },
  } }),
}));

const firstId = '00000000-0000-4000-8000-000000000100';
const nextId = '00000000-0000-4000-8000-000000000101';
const source = {
  id: '00000000-0000-4000-8000-000000000300',
  key: 'crm', name: '合成目录源', lifecycle: 'enabled',
};
const base: DatasetDetail = {
  id: firstId, kind: 'lake', storage: 'file_snapshot', origin: 'upload',
  space: 'raw', name: 'orders', full_name: 'raw.orders', label: '合成订单文件',
  description: '普通合成详情', row_meaning: '每行一笔订单', api_only: false,
  source: null, owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成负责人' },
  primary_key: [], required_filters: [], row_estimate: null, large_table: false,
  freshness: { last_loaded_at: '2026-12-24T18:04:05Z', last_snapshot_id: null, stale: false },
  quality_status: 'unknown', schema_drift: null, upstream_deleted: false,
  my_actions: ['discover'], policy_version: null, source_config_version: null,
  created_at: '2026-12-20T00:00:00Z', updated_at: '2026-12-30T05:06:07Z',
  columns: [{
    id: '00000000-0000-4000-8000-000000000400', name: 'amount', label: '合成金额',
    logical_type: 'decimal(7,3)', engine_type: 'DECIMAL(7,3)', nullable: true,
    semantic_type: 'money', sensitivity: 'internal', sensitivity_pending: false,
    sensitivity_auto_raised: false, mask_fn: null, description: '已返回字段说明',
    is_system: false, suspected_credential: false, deprecated: false, removed: false, my_rule: 'visible',
  }],
};
const responses = new Map<string, unknown>();
const groupName = '来源与新鲜度（当前返回）';

// Invalid/missing values below are read-only projection fixtures, not valid server output.
function projected(patch: Record<string, unknown>): DatasetDetail {
  return { ...base, ...patch } as unknown as DatasetDetail;
}
function upstream(kind: 'federated' | 'api', id = firstId): DatasetDetail {
  return {
    ...base, id, kind, storage: null, origin: kind === 'api' ? 'endpoint' : 'table',
    space: source.key, full_name: 'crm.orders', source, source_config_version: 3, api_only: kind === 'api',
    freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false },
  };
}
function pending<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let accept: ((value: T) => void) | undefined;
  const promise = new Promise<T>((resolve) => { accept = resolve; });
  return { promise, resolve: (value) => {
    if (!accept) throw new Error('Synthetic detail promise was not initialized');
    accept(value);
  } };
}
function renderPage(): ReturnType<typeof render> {
  return render(<MemoryRouter initialEntries={['/datasets/' + firstId]}>
    <Link to={'/datasets/' + nextId}>下一合成数据集</Link>
    <Routes><Route path="/datasets/:id" element={<Dataset />} /></Routes>
  </MemoryRouter>);
}
function exactReads(ids: string[]): void {
  expect(fake.request.mock.calls.map(([method, path]) => [method, path]))
    .toEqual(ids.map(id => ['GET', '/datasets/' + id]));
  for (const [, , options] of fake.request.mock.calls) {
    expect(options).toEqual(expect.objectContaining({ signal: expect.any(AbortSignal) }));
  }
}
async function mount(value: DatasetDetail = base): Promise<ReturnType<typeof render>> {
  responses.set(firstId, value);
  fake.request.mockClear();
  const view = renderPage();
  await screen.findByRole('heading', { name: text => text === value.full_name });
  exactReads([firstId]);
  return view;
}
function facts(): HTMLElement {
  return screen.getByRole('region', { name: groupName });
}
function factValue(label: string): HTMLElement {
  const row = within(facts()).getByText(label, { exact: true }).closest('tr');
  if (!row) throw new Error('Synthetic detail fact row was not rendered');
  return within(row).getByRole('cell');
}
function fact(label: string, value: string): void {
  expect(factValue(label).textContent).toBe(value);
}
function noFreshnessGuarantee(): void {
  expect(within(facts()).queryByText(/数据最新|数据已更新|已刷新完成/)).toBeNull();
}

beforeEach(() => {
  responses.clear();
  responses.set(firstId, base);
  fake.timezone = 'Asia/Shanghai';
  fake.network.mockReset();
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET') {
      for (const [id, value] of responses) {
        if (path === '/datasets/' + id) return value;
      }
    }
    throw new Error('Unexpected synthetic dataset origin request');
  });
  vi.stubGlobal('fetch', fake.network);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.network).not.toHaveBeenCalled();
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' &&
    [firstId, nextId].some(id => path === '/datasets/' + id))).toBe(true);
  vi.unstubAllGlobals();
});

describe('dataset origin and freshness from one returned detail', () => {
  it('shows returned file snapshot facts to a discover-only reader without changing the old overview', async () => {
    await mount();
    fact('分类', '湖表');
    fact('存储方式', '文件快照');
    fact('所属空间', 'raw');
    fact('所属数据源', '本次未提供来源');
    fact('最近落地', '2026-12-25 02:04');
    expect(within(factValue('最近落地')).getByText('2026-12-25 02:04').getAttribute('title'))
      .toBe('2026-12-25 02:04:05（业务时区 Asia/Shanghai）');
    fact('新鲜度标记', '服务端未标记过旧');
    expect(screen.getByText('合成订单文件', { exact: true })).toBeTruthy();
    expect(screen.getByText('合成负责人', { exact: true })).toBeTruthy();
    expect(screen.getByText('lake', { exact: true })).toBeTruthy();
    expect(screen.getByRole('heading', { name: '字段（当前返回 1 列）' })).toBeTruthy();
    expect(screen.getByRole('cell', { name: text => text === 'amount' })).toBeTruthy();
    expect(screen.getByRole('cell', { name: text => text === '合成金额' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '编辑说明' })).toBeNull();
    expect(screen.queryByRole('button', { name: '生成编目建议' })).toBeNull();
    expect(within(facts()).queryByRole('link')).toBeNull();
    expect(within(facts()).queryByRole('button')).toBeNull();
    noFreshnessGuarantee();
    exactReads([firstId]);
  });

  it('distinguishes returned DuckLake sync metadata from a file snapshot without running either engine', async () => {
    await mount({ ...base, storage: 'ducklake', origin: 'sync', space: 'raw' });
    fact('分类', '湖表');
    fact('存储方式', 'DuckLake');
    fact('所属空间', 'raw');
    fact('所属数据源', '本次未提供来源');
    expect(within(facts()).queryByText('文件快照', { exact: true })).toBeNull();
    exactReads([firstId]);
  });

  it.each(['federated', 'api'] as const)('shows only the already-returned %s source name as text', async (kind) => {
    const value = upstream(kind);
    const originalName = '合成目录源 A&B（华东）';
    await mount({ ...value, source: { ...source, name: originalName } });
    fact('分类', kind === 'api' ? '接口数据集' : '直连数据集');
    fact('存储方式', '不适用（非湖表）');
    fact('所属空间', 'crm');
    fact('所属数据源', originalName);
    fact('最近落地', '本次未提供有效落地时间');
    expect(factValue('所属数据源').querySelector('b')).toBeNull();
    expect(within(facts()).queryByRole('link')).toBeNull();
    expect(within(facts()).queryByRole('button')).toBeNull();
    exactReads([firstId]);
  });

  it('does not infer a source from the space, logical name or malformed source projection', async () => {
    const values: unknown[] = [
      null, undefined, { name: source.name }, { ...source, id: 'not-a-uuid' },
      { ...source, name: '  ' }, { ...source, key: '' }, { ...source, lifecycle: 'deleted' },
    ];
    for (const value of values) {
      const view = await mount(projected({ ...upstream('federated'), source: value, source_config_version: null }));
      fact('所属空间', 'crm');
      fact('所属数据源', '本次未提供来源');
      expect(within(facts()).queryByRole('link')).toBeNull();
      exactReads([firstId]);
      view.unmount();
    }
  });

  it('keeps missing or inconsistent classification, storage and space explicitly unprovided', async () => {
    const values = [
      { patch: { kind: undefined, storage: undefined, space: undefined },
        category: '本次未提供有效分类', space: '本次未提供空间' },
      { patch: { kind: 'unknown_kind', storage: 'other_storage', space: 17 },
        category: '本次未提供有效分类', space: '本次未提供空间' },
      { patch: { kind: 'lake', storage: null, space: '  ' },
        category: '湖表', space: '本次未提供空间' },
      { patch: { ...upstream('federated'), storage: 'file_snapshot' },
        category: '直连数据集', space: 'crm' },
    ];
    for (const value of values) {
      const view = await mount(projected(value.patch));
      fact('分类', value.category);
      fact('存储方式', '本次未提供有效存储方式');
      fact('所属空间', value.space);
      exactReads([firstId]);
      view.unmount();
    }
  });

  it('uses equivalent instants with explicit offsets and fractional seconds across a calendar day', async () => {
    for (const value of ['2026-12-24T13:04:05.123456-05:00', '2026-12-25T02:04:05.123456+08:00']) {
      const view = await mount({ ...base, freshness: { ...base.freshness, last_loaded_at: value } });
      fact('最近落地', '2026-12-25 02:04');
      expect(within(factValue('最近落地')).getByText('2026-12-25 02:04').getAttribute('title'))
        .toBe('2026-12-25 02:04:05（业务时区 Asia/Shanghai）');
      exactReads([firstId]);
      view.unmount();
    }
  });

  it('uses the returned business timezone for minute text and second-precision hover information', async () => {
    fake.timezone = 'America/New_York';
    await mount();
    fact('最近落地', '2026-12-24 13:04');
    expect(within(factValue('最近落地')).getByText('2026-12-24 13:04').getAttribute('title'))
      .toBe('2026-12-24 13:04:05（业务时区 America/New_York）');
    expect(facts().textContent).not.toContain('2026-12-25 02:04');
    exactReads([firstId]);
  });

  it('does not replace missing or invalid loaded instants with updated_at or host-local parsing', async () => {
    const values = [
      null, undefined, '', '2026-12-24', '2026-12-24T18:04:05',
      '2026-02-30T18:04:05Z', '2026-12-24T18:04:05Z ', 'not-a-date',
    ];
    for (const value of values) {
      const view = await mount(projected({
        freshness: { ...base.freshness, last_loaded_at: value },
      }));
      fact('最近落地', '本次未提供有效落地时间');
      expect(factValue('最近落地').querySelector('[title]')).toBeNull();
      expect(facts().textContent).not.toContain('2026-12-30');
      exactReads([firstId]);
      view.unmount();
    }
  });

  it('does not substitute the host timezone when the business timezone is unavailable', async () => {
    for (const timezone of [undefined, '', 'Not/A_Zone']) {
      fake.timezone = timezone;
      const view = await mount();
      fact('最近落地', '业务时区不可用，无法显示落地时间');
      expect(factValue('最近落地').querySelector('[title]')).toBeNull();
      expect(facts().textContent).not.toMatch(/2026-12-(24|25) /);
      exactReads([firstId]);
      view.unmount();
    }
  });

  it('reports only the actual stale boolean and never guarantees that data is current', async () => {
    const values: { freshness: unknown; text: string; upstreamDeleted?: boolean }[] = [
      { freshness: { ...base.freshness, stale: true }, text: '服务端标记过旧', upstreamDeleted: true },
      { freshness: { ...base.freshness, stale: false }, text: '服务端未标记过旧' },
      { freshness: { last_loaded_at: null, last_snapshot_id: null }, text: '本次未提供新鲜度标记' },
      { freshness: { ...base.freshness, stale: 'true' }, text: '本次未提供新鲜度标记' },
      { freshness: null, text: '本次未提供新鲜度标记' },
      { freshness: undefined, text: '本次未提供新鲜度标记' },
    ];
    for (const value of values) {
      const view = await mount(projected({ freshness: value.freshness, upstream_deleted: value.upstreamDeleted === true }));
      fact('新鲜度标记', value.text);
      for (const other of ['服务端标记过旧', '服务端未标记过旧', '本次未提供新鲜度标记']) {
        if (other !== value.text) expect(within(factValue('新鲜度标记')).queryByText(other, { exact: true })).toBeNull();
      }
      noFreshnessGuarantee();
      exactReads([firstId]);
      view.unmount();
    }
  });

  it('withholds the new facts when the returned dataset id differs from the current route', async () => {
    await mount({ ...upstream('federated', nextId), full_name: 'crm.other_order' });
    expect(screen.queryByRole('region', { name: groupName })).toBeNull();
    expect(screen.queryByText(source.name, { exact: true })).toBeNull();
    exactReads([firstId]);
  });

  it('does not manufacture detail facts after a failed original GET', async () => {
    fake.request.mockRejectedValueOnce(new Error('Synthetic detail unavailable'));
    renderPage();
    expect(screen.queryByRole('region', { name: groupName })).toBeNull();
    await screen.findByRole('button', { name: /^重 ?试$/ });
    expect(screen.queryByRole('region', { name: groupName })).toBeNull();
    expect(screen.queryByText(source.name, { exact: true })).toBeNull();
    exactReads([firstId]);
  });

  it('removes old origin facts on route change before displaying the next returned detail', async () => {
    const next = pending<DatasetDetail>();
    const value = { ...upstream('federated', nextId), name: 'returns', full_name: 'crm.returns',
      source: { ...source, name: '下一合成源' }, owner: { ...base.owner, name: '下一合成负责人' } };
    responses.set(nextId, value);
    fake.request.mockImplementation(async (method, path) => {
      if (method === 'GET' && path === '/datasets/' + firstId) return base;
      if (method === 'GET' && path === '/datasets/' + nextId) return next.promise;
      throw new Error('Unexpected synthetic route-change request');
    });
    await mount();
    fact('存储方式', '文件快照');
    fireEvent.click(screen.getByRole('link', { name: '下一合成数据集' }));
    await waitFor(() => exactReads([firstId, nextId]));
    expect(screen.queryByRole('region', { name: groupName })).toBeNull();
    expect(screen.queryByText('合成负责人', { exact: true })).toBeNull();
    await act(async () => { next.resolve(value); });
    await screen.findByRole('heading', { name: text => text === 'crm.returns' });
    fact('分类', '直连数据集');
    fact('所属空间', 'crm');
    fact('所属数据源', '下一合成源');
    fact('最近落地', '本次未提供有效落地时间');
    expect(screen.getByText('下一合成负责人', { exact: true })).toBeTruthy();
    expect(within(facts()).queryByText('文件快照', { exact: true })).toBeNull();
    exactReads([firstId, nextId]);
  });

  it('ignores an aborted old detail receipt after normal navigation to another dataset', async () => {
    const previous = pending<DatasetDetail>();
    const value = { ...upstream('api', nextId), name: 'events', full_name: 'crm.events',
      source: { ...source, name: '当前合成接口源' } };
    responses.set(nextId, value);
    fake.request.mockImplementation(async (method, path) => {
      if (method === 'GET' && path === '/datasets/' + firstId) return previous.promise;
      if (method === 'GET' && path === '/datasets/' + nextId) return value;
      throw new Error('Unexpected synthetic delayed-detail request');
    });
    const view = renderPage();
    await waitFor(() => exactReads([firstId]));
    const oldSignal = fake.request.mock.calls[0]?.[2]?.signal;
    expect(oldSignal?.aborted).toBe(false);
    expect(screen.queryByRole('region', { name: groupName })).toBeNull();
    fireEvent.click(screen.getByRole('link', { name: '下一合成数据集' }));
    await screen.findByRole('heading', { name: text => text === 'crm.events' });
    expect(oldSignal?.aborted).toBe(true);
    fact('分类', '接口数据集');
    fact('所属数据源', '当前合成接口源');
    await act(async () => { previous.resolve({ ...upstream('federated'),
      source: { ...source, name: '已离开合成源' }, freshness: { ...base.freshness, stale: true } }); });
    fact('分类', '接口数据集');
    fact('所属数据源', '当前合成接口源');
    fact('最近落地', '本次未提供有效落地时间');
    expect(screen.queryByText('已离开合成源', { exact: true })).toBeNull();
    expect(within(facts()).queryByText('服务端标记过旧', { exact: true })).toBeNull();
    exactReads([firstId, nextId]);
    view.unmount();
    expect(fake.request.mock.calls[1]?.[2]?.signal?.aborted).toBe(true);
  });
});
