import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import type { Me } from '../../app/session';
import type * as DraftModule from '../../shared/draftStore';
import { SqlWorkspaceProvider } from '../sql/workspace';
import { Catalog } from './Catalog';
import { Dataset } from './Dataset';

type DatasetRead = components['schemas']['DatasetRead'];
type DatasetDetail = components['schemas']['DatasetDetail'];
type DatasetList = components['schemas']['DatasetList'];
type TreeOut = components['schemas']['TreeOut'];
const fake = vi.hoisted(() => ({
  me: undefined as Me | undefined,
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  network: vi.fn(),
  takeDraft: vi.fn<(tenant: string, user: string, editor: string) => string | null>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: fake.me }) }));
vi.mock('../../shared/draftStore', async () => ({
  ...await vi.importActual<typeof DraftModule>('../../shared/draftStore'), takeDraft: fake.takeDraft,
}));

const treePath = '/catalog/tree?purpose=query';
const neutralPath = '/datasets?limit=20&offset=0';
const ownerId = '00000000-0000-4000-8000-000000000901';
const readerId = '00000000-0000-4000-8000-000000000902';
const markedLabel = '已标记过旧';
const unmarkedLabel = '未标记过旧';
const allLabel = '全部新鲜度';
const invalidNotice = '新鲜度筛选无效，请清除后重新选择。';
const staleControl = '数据集新鲜度';
function record(index: number, stale: boolean): DatasetRead {
  const name = 'orders_' + String(index).padStart(2, '0');
  const loadedAt = stale ? '2026-12-24T18:04:05Z' : index % 2 === 0 ? null : '2020-01-01T00:00:00Z';
  return {
    id: '00000000-0000-4000-8000-' + String(index).padStart(12, '0'),
    space: 'raw', name, full_name: 'raw.' + name, label: '合成订单 ' + String(index),
    description: '已返回的普通合成目录元数据', row_meaning: '每行一个合成编号',
    kind: 'lake', storage: 'file_snapshot', origin: 'upload', source: null,
    primary_key: [], required_filters: [], api_only: false,
    owner: { id: ownerId, name: '合成目录负责人' }, row_estimate: stale ? null : 3, large_table: false,
    freshness: {
      last_loaded_at: loadedAt,
      last_snapshot_id: null, stale,
    },
    quality_status: 'warn', schema_drift: null, upstream_deleted: stale,
    my_actions: stale ? ['discover'] : ['discover', 'query'],
    created_at: loadedAt ?? '2026-12-20T00:00:00Z', updated_at: '2026-12-24T18:04:05Z',
  };
}
// These are fixed already-authorized response projections, not a second filtering implementation.
const marked = Array.from({ length: 21 }, (_, index) => record(index + 1, true));
const unmarked = Array.from({ length: 21 }, (_, index) => record(index + 22, false));
const allRows = [...marked, ...unmarked];
function required(rows: DatasetRead[], index: number): DatasetRead {
  const value = rows[index];
  if (!value) throw new Error('Missing fixed ordinary freshness projection');
  return value;
}
const first = required(marked, 0);
const last = required(marked, 20);
const firstUnmarked = required(unmarked, 0);
function detail(row: DatasetRead): DatasetDetail {
  return {
    ...row, policy_version: null, source_config_version: null,
    columns: [{
      id: '00000000-0000-4000-8000-000000000500', name: 'code', label: '合成编号',
      description: '原详情已返回的字段', logical_type: 'string', engine_type: 'VARCHAR', nullable: false,
      semantic_type: 'code', sensitivity: 'internal', sensitivity_pending: false,
      sensitivity_auto_raised: false, mask_fn: null, is_system: false, suspected_credential: false,
      deprecated: false, removed: false, my_rule: 'visible',
    }],
  };
}
const tree: TreeOut = { spaces: [{
  key: 'raw', label: 'raw', kind: 'lake',
  datasets: [
    ...marked.map(row => ({ id: row.id, name: row.name, label: row.label, kind: row.kind, queryable: false, api_only: false })),
    ...unmarked.map(row => ({ id: row.id, name: row.name, label: row.label, kind: row.kind, queryable: true, api_only: false })),
  ],
}] };
function member(tier = 2): Me {
  return {
    user: { id: readerId, name: '合成只读成员', email: 'stale-reader@example.invalid', identity: 'member' },
    tenant: { id: '00000000-0000-4000-8000-000000000900', name: '合成目录机构' },
    features: ['df.catalog.view', 'df.sql.use'],
    deployment: { mode: 'single', tier, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'Asia/Shanghai', week_start: 'monday',
    limits: {
      sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 },
      export: { max_rows: 1000000, timeout_seconds: 300 },
    },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
const responses = new Map<string, DatasetList | Promise<DatasetList> | Error>();
let unexpected: string[];
function keyOf(path: string): string {
  const url = new URL(path, 'https://catalog.example.invalid');
  url.searchParams.sort();
  return url.pathname + url.search;
}
function returned(path: string, items: DatasetRead[], total = items.length): void {
  responses.set(keyOf(path), { items, total });
}
function paths(): string[] {
  return fake.request.mock.calls.map(([method, path]) => {
    expect(method).toBe('GET');
    return path;
  });
}
function exactReads(expected: string[]): void {
  expect(paths().map(keyOf)).toEqual(expected.map(keyOf));
  for (const [, , options] of fake.request.mock.calls) {
    expect(options?.signal).toBeInstanceOf(AbortSignal);
    expect(options?.body).toBeUndefined();
  }
  expect(fake.network).not.toHaveBeenCalled();
  expect(fake.takeDraft).not.toHaveBeenCalled();
}
function lastListPath(): string {
  const call = fake.request.mock.calls.filter(([, path]) => path.startsWith('/datasets?')).at(-1);
  if (!call) throw new Error('Expected an original catalog list GET');
  return call[1];
}
function Tools(): ReactElement {
  const location = useLocation(), navigate = useNavigate();
  return <>
    <output data-testid="catalog-stale-location">{location.pathname + location.search}</output>
    <button onClick={() => { void navigate(-1); }}>浏览历史后退</button>
  </>;
}
function renderPage(entry = '/catalog'): ReturnType<typeof render> {
  return render(<MemoryRouter initialEntries={[entry]}><SqlWorkspaceProvider><Tools /><Routes>
    <Route path="/catalog" element={<Catalog />} />
    <Route path="/datasets/:id" element={<Dataset />} />
  </Routes></SqlWorkspaceProvider></MemoryRouter>);
}
function location(): string {
  return screen.getByTestId('catalog-stale-location').textContent ?? '';
}
function params(): URLSearchParams {
  return new URLSearchParams(location().split('?')[1] ?? '');
}
function names(): string[] {
  return within(screen.getByRole('table')).queryAllByRole('link')
    .filter(link => (link.getAttribute('href') ?? '').startsWith('/datasets/'))
    .map(link => {
      const value = link.textContent?.match(/raw\.orders_\d+/)?.[0];
      if (!value) throw new Error('Expected a real ordinary dataset row');
      return value;
    });
}
function rowOf(row: DatasetRead): HTMLElement {
  const value = screen.getByText(row.full_name, { exact: true }).closest('tr');
  if (!value) throw new Error('Expected the original catalog table row');
  return value;
}
function selected(label: string): void {
  const box = screen.getByRole('combobox', { name: staleControl }).closest('.ant-select');
  if (!box) throw new Error('Expected the original Ant Design selection control');
  expect(within(box as HTMLElement).getByText(label, { selector: '.ant-select-selection-item' })).toBeTruthy();
}
async function choose(label: string): Promise<void> {
  fireEvent.mouseDown(screen.getByRole('combobox', { name: staleControl }));
  fireEvent.click(await screen.findByText(label, { selector: '.ant-select-item-option-content' }));
}
function noGuarantee(): void {
  expect(screen.queryByText(/数据最新|最新数据|保证新鲜|已刷新完成/)).toBeNull();
}
function pending<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let accept: ((value: T) => void) | undefined;
  const promise = new Promise<T>(resolve => { accept = resolve; });
  return { promise, resolve: value => {
    if (!accept) throw new Error('Synthetic list promise was not initialized');
    accept(value);
  } };
}

beforeEach(() => {
  fake.me = member();
  fake.network.mockReset();
  fake.takeDraft.mockReset();
  unexpected = [];
  responses.clear();
  returned(neutralPath, [first, firstUnmarked]);
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET' && path === treePath) return tree;
    if (method === 'GET' && allRows.some(row => path === '/datasets/' + row.id)) {
      const value = allRows.find(row => path === '/datasets/' + row.id);
      if (!value) throw new Error('Missing ordinary detail projection');
      return detail(value);
    }
    if (method === 'GET' && path.startsWith('/datasets?')) {
      const value = responses.get(keyOf(path));
      if (value instanceof Error) throw value;
      if (value !== undefined) return value;
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Unexpected synthetic freshness request');
  });
  vi.stubGlobal('fetch', fake.network);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.network).not.toHaveBeenCalled();
  expect(fake.takeDraft).not.toHaveBeenCalled();
  for (const [method, path, options] of fake.request.mock.calls) {
    expect(method).toBe('GET');
    expect(path === treePath || path.startsWith('/datasets?') || allRows.some(row => path === '/datasets/' + row.id)).toBe(true);
    expect(options?.signal).toBeInstanceOf(AbortSignal);
    expect(options?.body).toBeUndefined();
    if (path.startsWith('/datasets?')) {
      const query = new URLSearchParams(path.split('?')[1]);
      expect([...query.keys()].every(key => ['limit', 'offset', 'q', 'kind', 'sort', 'space', 'quality_status', 'owner_id', 'stale'].includes(key))).toBe(true);
      const stale = query.getAll('stale');
      expect(stale.length).toBeLessThanOrEqual(1);
      expect(stale.length === 0 || stale[0] === 'true' || stale[0] === 'false').toBe(true);
    }
  }
  vi.unstubAllGlobals();
});

describe('catalog freshness selection from the original returned metadata', () => {
  it('keeps the neutral request byte-for-byte and offers only the three non-promissory choices', async () => {
    renderPage();
    await screen.findByText(first.full_name, { exact: true });
    expect(paths()).toEqual([treePath, neutralPath]);
    selected(allLabel);
    expect(screen.queryByRole('button', { name: '清除新鲜度筛选' })).toBeNull();
    expect(params().has('stale')).toBe(false);
    const readOnly = rowOf(first), queryable = rowOf(firstUnmarked);
    expect(within(readOnly).getByText('仅可见目录', { exact: true })).toBeTruthy();
    expect(within(readOnly).queryByRole('button', { name: '在 SQL 控制台打开' })).toBeNull();
    expect(within(queryable).getByRole('button', { name: '在 SQL 控制台打开' })).toBeTruthy();
    fireEvent.mouseDown(screen.getByRole('combobox', { name: staleControl }));
    await screen.findByText(markedLabel, { selector: '.ant-select-item-option-content' });
    expect(Array.from(document.querySelectorAll('.ant-select-item-option-content')).map(node => node.textContent))
      .toEqual([allLabel, markedLabel, unmarkedLabel]);
    noGuarantee();
    exactReads([treePath, neutralPath]);
  });

  it('uses the returned two-page total and preserves the marked page through detail and real history back', async () => {
    const pageOne = neutralPath + '&stale=true';
    const pageTwo = '/datasets?limit=20&offset=20&stale=true';
    returned(pageOne, marked.slice(0, 20), 21);
    returned(pageTwo, [last], 21);
    // This old no-filter page is a baseline response only, not a fallback permitted by the test.
    returned(neutralPath, allRows.slice(0, 20), 42);
    returned('/datasets?limit=20&offset=20', allRows.slice(20, 40), 42);
    renderPage('/catalog?stale=true&limit=20&offset=20&view=compact');
    await screen.findByText(last.full_name, { exact: true });
    selected(markedLabel);
    expect(names()).toEqual([last.full_name]);
    expect(screen.getByTitle('2')).toBeTruthy();
    expect(screen.queryByTitle('3')).toBeNull();
    exactReads([treePath, pageTwo]);
    fireEvent.click(screen.getByTitle('1'));
    await screen.findByText(first.full_name, { exact: true });
    expect(names()).toEqual(marked.slice(0, 20).map(row => row.full_name));
    fireEvent.click(screen.getByTitle('2'));
    await screen.findByText(last.full_name, { exact: true });
    const beforeDetail = location();
    expect(Object.fromEntries(params())).toEqual({ stale: 'true', limit: '20', offset: '20', view: 'compact' });
    fireEvent.click(within(rowOf(last)).getByRole('link', { name: text => text.includes(last.full_name) }));
    await screen.findByRole('heading', { name: text => text === last.full_name });
    expect(location()).toBe('/datasets/' + last.id);
    const facts = screen.getByRole('region', { name: '来源与新鲜度（当前返回）' });
    expect(within(facts).getByText('服务端标记过旧', { exact: true })).toBeTruthy();
    expect(within(facts).getByText('2026-12-25 02:04', { exact: true }).getAttribute('title'))
      .toBe('2026-12-25 02:04:05（业务时区 Asia/Shanghai）');
    expect(screen.queryByRole('button', { name: '编辑说明' })).toBeNull();
    expect(screen.queryByRole('button', { name: '生成编目建议' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '浏览历史后退' }));
    await screen.findByText(last.full_name, { exact: true });
    expect(location()).toBe(beforeDetail);
    selected(markedLabel);
    expect(names()).toEqual([last.full_name]);
    expect(screen.queryByTitle('3')).toBeNull();
    exactReads([treePath, pageTwo, pageOne, pageTwo, '/datasets/' + last.id, treePath, pageTwo]);
    noGuarantee();
  });

  it('intersects the URL choices without dropping old filters and resets only offset when changing or clearing stale', async () => {
    const query = '&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn&owner_id=' + ownerId;
    const initial = '/datasets?limit=20&offset=20' + query + '&stale=true';
    const markedFirst = neutralPath + query + '&stale=true';
    const unmarkedFirst = neutralPath + query + '&stale=false';
    const unmarkedSecond = '/datasets?limit=20&offset=20' + query + '&stale=false';
    const neutral = neutralPath + query;
    returned(initial, [last], 21);
    returned(markedFirst, marked.slice(0, 20), 21);
    returned(unmarkedFirst, unmarked.slice(0, 20), 21);
    returned(unmarkedSecond, [required(unmarked, 20)], 21);
    returned(neutral, allRows.slice(0, 20), 42);
    returned('/datasets?limit=20&offset=20' + query, allRows.slice(20, 40), 42);
    renderPage('/catalog?q=orders&kind=lake&space=raw&quality_status=warn&owner_id=' + ownerId +
      '&sort=-updated_at&limit=20&offset=20&view=compact&stale=true');
    await screen.findByText(last.full_name, { exact: true });
    await choose(unmarkedLabel);
    await screen.findByText(firstUnmarked.full_name, { exact: true });
    expect(names()).toEqual(unmarked.slice(0, 20).map(row => row.full_name));
    selected(unmarkedLabel);
    const keep = { q: 'orders', kind: 'lake', space: 'raw', quality_status: 'warn', owner_id: ownerId,
      sort: '-updated_at', limit: '20', view: 'compact' };
    expect(Object.fromEntries(params())).toEqual({ ...keep, stale: 'false' });
    expect(screen.getByTitle('2')).toBeTruthy();
    expect(screen.queryByTitle('3')).toBeNull();
    // Missing or old timestamps are still the returned unmarked rows, not an age calculation.
    expect(within(rowOf(firstUnmarked)).getByText('最近写入：未提供时间', { exact: true })).toBeTruthy();
    expect(within(rowOf(required(unmarked, 1))).getByText('最近写入：2020-01-01 08:00', { exact: true })).toBeTruthy();
    fireEvent.click(screen.getByTitle('2'));
    await screen.findByText(required(unmarked, 20).full_name, { exact: true });
    expect(params().get('offset')).toBe('20');
    fireEvent.click(screen.getByRole('button', { name: '清除新鲜度筛选' }));
    await screen.findByText(first.full_name, { exact: true });
    expect(Object.fromEntries(params())).toEqual(keep);
    expect(lastListPath()).toBe(neutral);
    selected(allLabel);
    expect(screen.getByTitle('3')).toBeTruthy();
    await choose(markedLabel);
    await screen.findByText(first.full_name, { exact: true });
    await waitFor(() => expect(keyOf(lastListPath())).toBe(keyOf(markedFirst)));
    expect(Object.fromEntries(params())).toEqual({ ...keep, stale: 'true' });
    await choose(allLabel);
    await waitFor(() => expect(lastListPath()).toBe(neutral));
    expect(Object.fromEntries(params())).toEqual(keep);
    exactReads([treePath, initial, unmarkedFirst, unmarkedSecond, neutral, markedFirst, neutral]);
    noGuarantee();
  });

  it('holds empty malformed and repeated stale URLs without a broad read until an explicit clear or valid choice', async () => {
    const values = ['', 'TRUE', '0', 'null', 'true&stale=false', 'true&stale=true'];
    const neutral = '/datasets?limit=50&offset=0&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn&owner_id=' + ownerId;
    const oldPage = '/datasets?limit=50&offset=50&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn&owner_id=' + ownerId;
    returned(neutral, [firstUnmarked], 1);
    returned(oldPage, [], 1);
    returned(neutral + '&stale=false', [firstUnmarked], 1);
    for (const value of values) {
      fake.request.mockClear();
      const entry = '/catalog?q=orders&kind=lake&space=raw&quality_status=warn&owner_id=' + ownerId +
        '&sort=-updated_at&limit=50&offset=50&view=compact&stale=' + value;
      const view = renderPage(entry);
      await screen.findByText(invalidNotice, { exact: true });
      await screen.findByText('新鲜度筛选无效', { exact: true });
      expect(location()).toBe(entry);
      expect(screen.getByText('无效新鲜度筛选', { exact: true })).toBeTruthy();
      expect(screen.queryByRole('button', { name: '清除筛选' })).toBeNull();
      exactReads([treePath]);
      fireEvent.click(screen.getByRole('button', { name: '清除新鲜度筛选' }));
      await screen.findByText(firstUnmarked.full_name, { exact: true });
      expect(Object.fromEntries(params())).toEqual({
        q: 'orders', kind: 'lake', space: 'raw', quality_status: 'warn', owner_id: ownerId,
        sort: '-updated_at', limit: '50', view: 'compact',
      });
      expect(lastListPath()).toBe(neutral);
      exactReads([treePath, neutral]);
      fireEvent.click(screen.getByRole('button', { name: '浏览历史后退' }));
      await screen.findByText(invalidNotice, { exact: true });
      expect(location()).toBe(entry);
      expect(screen.queryByText(firstUnmarked.full_name, { exact: true })).toBeNull();
      exactReads([treePath, neutral]);
      await choose(unmarkedLabel);
      await screen.findByText(firstUnmarked.full_name, { exact: true });
      expect(params().getAll('stale')).toEqual(['false']);
      expect(params().has('offset')).toBe(false);
      exactReads([treePath, neutral, neutral + '&stale=false']);
      view.unmount();
    }
    noGuarantee();
  });

  it('includes stale in genuine empty-result clearing and restores all filters through history', async () => {
    const filtered = '/datasets?limit=50&offset=50&q=missing&kind=lake&sort=-updated_at&space=raw&quality_status=warn&owner_id=' + ownerId + '&stale=true';
    const oldFiltered = filtered.slice(0, -'&stale=true'.length);
    const cleared = '/datasets?limit=50&offset=0&sort=-updated_at';
    returned(filtered, [], 0);
    returned(oldFiltered, [], 0);
    returned(cleared, [firstUnmarked], 1);
    const entry = '/catalog?q=missing&kind=lake&space=raw&quality_status=warn&owner_id=' + ownerId +
      '&sort=-updated_at&limit=50&offset=50&view=compact&stale=true';
    renderPage(entry);
    await screen.findByText('没有符合条件的数据集', { exact: true });
    selected(markedLabel);
    fireEvent.click(screen.getByRole('button', { name: '清除筛选' }));
    await screen.findByText(firstUnmarked.full_name, { exact: true });
    expect(Object.fromEntries(params())).toEqual({ sort: '-updated_at', limit: '50', view: 'compact' });
    expect(lastListPath()).toBe(cleared);
    selected(allLabel);
    fireEvent.click(screen.getByRole('button', { name: '浏览历史后退' }));
    await screen.findByRole('button', { name: '清除筛选' });
    expect(location()).toBe(entry);
    selected(markedLabel);
    expect(names()).toEqual([]);
    exactReads([treePath, filtered, cleared, filtered]);
    noGuarantee();
  });

  it('ignores an aborted marked receipt after changing to the unmarked response', async () => {
    const markedPath = neutralPath + '&stale=true', unmarkedPath = neutralPath + '&stale=false';
    const delayed = pending<DatasetList>();
    responses.set(keyOf(markedPath), delayed.promise);
    returned(unmarkedPath, [firstUnmarked], 1);
    renderPage('/catalog?stale=true');
    await waitFor(() => exactReads([treePath, markedPath]));
    const previous = fake.request.mock.calls.find(([, path]) => keyOf(path) === keyOf(markedPath))?.[2]?.signal;
    expect(previous?.aborted).toBe(false);
    expect(screen.queryByText(first.full_name, { exact: true })).toBeNull();
    await choose(unmarkedLabel);
    await screen.findByText(firstUnmarked.full_name, { exact: true });
    expect(previous?.aborted).toBe(true);
    selected(unmarkedLabel);
    await act(async () => { delayed.resolve({ items: [first], total: 21 }); });
    expect(names()).toEqual([firstUnmarked.full_name]);
    expect(screen.queryByText(first.full_name, { exact: true })).toBeNull();
    expect(params().get('stale')).toBe('false');
    exactReads([treePath, markedPath, unmarkedPath]);
    noGuarantee();
  });

  it('keeps failed and out-of-range marked pages honest without automatically reading an unfiltered catalog', async () => {
    const markedPath = '/datasets?limit=20&offset=20&stale=true';
    returned('/datasets?limit=20&offset=20', [], 1);
    const modes = ['out-of-range', 'failure'] as const;
    for (const mode of modes) {
      fake.request.mockClear();
      if (mode === 'failure') responses.set(keyOf(markedPath), new Error('Synthetic selected catalog unavailable'));
      else returned(markedPath, [], 1);
      const view = renderPage('/catalog?stale=true&limit=20&offset=20');
      if (mode === 'failure') await screen.findByRole('button', { name: /^重 ?试$/ });
      else await screen.findByText('当前页没有数据集', { exact: true });
      selected(markedLabel);
      expect(screen.queryByRole('button', { name: '清除筛选' })).toBeNull();
      expect(screen.queryByText('没有符合条件的数据集', { exact: true })).toBeNull();
      expect(names()).toEqual([]);
      expect(params().get('stale')).toBe('true');
      expect(params().get('offset')).toBe('20');
      exactReads([treePath, markedPath]);
      view.unmount();
    }
    noGuarantee();
  });

  it('keeps freshness independent of tier-gated quality and omits the new query again when cleared', async () => {
    fake.me = member(1);
    const markedPath = neutralPath + '&stale=true';
    returned(markedPath, [first], 1);
    renderPage('/catalog?quality_status=failed&stale=true&view=compact');
    await screen.findByText(first.full_name, { exact: true });
    selected(markedLabel);
    expect(screen.queryByRole('combobox', { name: '数据质量状态' })).toBeNull();
    expect(params().get('quality_status')).toBe('failed');
    exactReads([treePath, markedPath]);
    fireEvent.click(screen.getByRole('button', { name: '清除新鲜度筛选' }));
    await screen.findByText(firstUnmarked.full_name, { exact: true });
    expect(Object.fromEntries(params())).toEqual({ quality_status: 'failed', view: 'compact' });
    expect(lastListPath()).toBe(neutralPath);
    selected(allLabel);
    exactReads([treePath, markedPath, neutralPath]);
    noGuarantee();
  });
});
