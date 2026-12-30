import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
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

const status = '仅可见目录';
const explanation = '你能看到它,但没有查询权限,请联系管理员授权';
const treePath = '/catalog/tree?purpose=query';
const listPath = '/datasets?limit=20&offset=0';
const filteredPath = listPath + '&q=missing';
const readerId = '00000000-0000-4000-8000-000000000901';
const firstId = '00000000-0000-4000-8000-000000000101';
const first: DatasetRead = {
  id: firstId, space: 'raw', name: 'catalog_file', full_name: 'raw.catalog_file',
  label: '合成目录文件', description: '普通已返回目录元数据', row_meaning: '每行一个合成编号',
  kind: 'lake', storage: 'file_snapshot', origin: 'upload', source: null,
  primary_key: [], required_filters: [], api_only: false,
  owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成目录负责人' },
  row_estimate: null, large_table: false,
  freshness: { last_loaded_at: '2026-12-24T18:04:05Z', last_snapshot_id: null, stale: false },
  quality_status: 'unknown', schema_drift: null, upstream_deleted: false, my_actions: ['discover'],
  created_at: '2026-12-20T00:00:00Z', updated_at: '2026-12-24T18:04:05Z',
};
const queryable: DatasetRead = {
  ...first, id: '00000000-0000-4000-8000-000000000102', name: 'queryable_file',
  full_name: 'raw.queryable_file', label: '合成可查询文件', row_estimate: 3,
  my_actions: ['discover', 'query'],
};
const detail: DatasetDetail = {
  ...first, policy_version: null, source_config_version: null,
  columns: [{
    id: '00000000-0000-4000-8000-000000000400', name: 'code', label: '合成编号',
    description: '原详情已返回的字段', logical_type: 'string', engine_type: 'VARCHAR', nullable: false,
    semantic_type: 'code', sensitivity: 'internal', sensitivity_pending: false,
    sensitivity_auto_raised: false, mask_fn: null, is_system: false, suspected_credential: false,
    deprecated: false, removed: false, my_rule: 'visible',
  }],
};
let pages: DatasetList[];
let pageReads: number;
let trees: TreeOut[];
let treeReads: number;
let listFailure: Error | null;
let treeFailure: Error | null;
let waitingList: Promise<DatasetList> | null;

function member(sql = true): Me {
  return {
    user: { id: readerId, name: '合成只读成员', email: 'catalog-reader@example.invalid', identity: 'member' },
    tenant: { id: '00000000-0000-4000-8000-000000000900', name: '合成目录机构' },
    features: sql ? ['df.catalog.view', 'df.sql.use'] : ['df.catalog.view'],
    deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'Asia/Shanghai', week_start: 'monday',
    limits: {
      sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 },
      export: { max_rows: 1000000, timeout_seconds: 300 },
    },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function list(items: DatasetRead[]): DatasetList {
  return { items, total: items.length };
}
function returnedTree(rows: ReadonlyArray<readonly [DatasetRead, boolean]>): TreeOut {
  const spaces: TreeOut['spaces'] = [];
  for (const [row, queryableFlag] of rows) {
    let space = spaces.find(item => item.key === row.space);
    if (!space) {
      space = { key: row.space, label: row.source?.name ?? row.space, kind: row.kind === 'lake' ? 'lake' : 'source', datasets: [] };
      spaces.push(space);
    }
    space.datasets.push({ id: row.id, name: row.name, label: row.label, kind: row.kind, queryable: queryableFlag, api_only: row.api_only });
  }
  return { spaces };
}
function projected(index: number, actions: unknown): DatasetRead {
  // Malformed/ambiguous action projections below are defensive UI fixtures, not valid authorization results.
  const row = {
    ...first, id: '00000000-0000-4000-8000-' + String(200 + index).padStart(12, '0'),
    name: 'projection_' + String(index), full_name: 'raw.projection_' + String(index),
    label: '合成投影 ' + String(index), my_actions: actions,
  };
  if (actions === undefined) {
    return Object.fromEntries(Object.entries(row).filter(([key]) => key !== 'my_actions')) as unknown as DatasetRead;
  }
  return row as unknown as DatasetRead;
}
function pending<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let accept: ((value: T) => void) | undefined;
  const promise = new Promise<T>(resolve => { accept = resolve; });
  return { promise, resolve: value => {
    if (!accept) throw new Error('Synthetic list promise was not initialized');
    accept(value);
  } };
}
function renderPage(entry = '/catalog'): ReturnType<typeof render> {
  return render(<MemoryRouter initialEntries={[entry]}><SqlWorkspaceProvider><Routes>
    <Route path="/catalog" element={<Catalog />} />
    <Route path="/datasets/:id" element={<Dataset />} />
  </Routes></SqlWorkspaceProvider></MemoryRouter>);
}
function rowOf(name: string): HTMLElement {
  const row = screen.getByText(name, { exact: true }).closest('tr');
  if (!row) throw new Error('Expected a real catalog table row');
  return row;
}
function exactReads(paths: string[]): void {
  expect(fake.request.mock.calls.map(([method, path]) => [method, path]))
    .toEqual(paths.map(path => ['GET', path]));
  for (const [, , options] of fake.request.mock.calls) {
    expect(options?.signal).toBeInstanceOf(AbortSignal);
    expect(options?.body).toBeUndefined();
  }
  expect(fake.network).not.toHaveBeenCalled();
  expect(fake.takeDraft).not.toHaveBeenCalled();
  expect(screen.queryByLabelText('SQL')).toBeNull();
}
function noAdvice(): void {
  expect(screen.queryByText(status, { exact: true })).toBeNull();
  expect(screen.queryByText(explanation, { exact: true })).toBeNull();
}
function noSql(row: HTMLElement): void {
  expect(within(row).queryByRole('button', { name: '在 SQL 控制台打开' })).toBeNull();
}

beforeEach(() => {
  fake.me = member();
  fake.network.mockReset();
  fake.takeDraft.mockReset();
  pages = [list([first, queryable])];
  trees = [returnedTree([[first, false], [queryable, true]])];
  treeReads = 0;
  pageReads = 0;
  listFailure = null;
  treeFailure = null;
  waitingList = null;
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method !== 'GET') throw new Error('Only the original read-only page requests are allowed');
    if (path === treePath) {
      const index = treeReads++;
      if (treeFailure) throw treeFailure;
      const response = trees[Math.min(index, trees.length - 1)];
      if (!response) throw new Error('Missing synthetic tree response');
      return response;
    }
    if (path === listPath || path === filteredPath) {
      const index = pageReads++;
      if (listFailure) throw listFailure;
      if (waitingList) return waitingList;
      const response = pages[Math.min(index, pages.length - 1)];
      if (!response) throw new Error('Missing synthetic list response');
      return response;
    }
    if (path === '/datasets/' + firstId) return detail;
    throw new Error('Unexpected synthetic catalog request');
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
  expect(fake.takeDraft).not.toHaveBeenCalled();
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' &&
    [treePath, listPath, filteredPath, '/datasets/' + firstId].includes(path))).toBe(true);
  vi.unstubAllGlobals();
});

describe('catalog discover-only explanation from the returned row', () => {
  it('keeps the original list detail return journey and replaces the notice with newly returned query actions', async () => {
    pages.push(list([{ ...first, my_actions: ['discover', 'query'], row_estimate: 3 }, queryable]));
    trees.push(returnedTree([[first, true], [queryable, true]]));
    renderPage();
    await screen.findByText(first.full_name, { exact: true });
    const readOnly = rowOf(first.full_name);
    const query = rowOf(queryable.full_name);
    expect(within(readOnly).getByText('discover', { exact: true })).toBeTruthy();
    expect(within(readOnly).getByText(status, { exact: true }).tabIndex).toBe(0);
    noSql(readOnly);
    expect(within(query).queryByText(status, { exact: true })).toBeNull();
    expect(within(query).getByRole('button', { name: '在 SQL 控制台打开' })).toBeTruthy();
    const link = within(readOnly).getByRole('link', { name: text => text.includes(first.full_name) });
    expect(link.getAttribute('href')).toBe('/datasets/' + firstId);
    exactReads([treePath, listPath]);

    fireEvent.click(link);
    await screen.findByRole('heading', { name: text => text === first.full_name });
    expect(screen.getByRole('region', { name: '来源与新鲜度（当前返回）' }).textContent).toContain('文件快照');
    expect(screen.getByText('合成目录负责人', { exact: true })).toBeTruthy();
    expect(screen.getByRole('heading', { name: '字段（当前返回 1 列）' })).toBeTruthy();
    expect(screen.getByRole('cell', { name: text => text === '合成编号' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '编辑说明' })).toBeNull();
    expect(screen.queryByRole('button', { name: '生成编目建议' })).toBeNull();
    exactReads([treePath, listPath, '/datasets/' + firstId]);

    fireEvent.click(screen.getByRole('link', { name: '数据目录' }));
    await screen.findByText(first.full_name, { exact: true });
    noAdvice();
    expect(within(rowOf(first.full_name)).getByText('query', { exact: true })).toBeTruthy();
    expect(within(rowOf(first.full_name)).getByRole('button', { name: '在 SQL 控制台打开' })).toBeTruthy();
    expect(within(rowOf(queryable.full_name)).getByRole('button', { name: '在 SQL 控制台打开' })).toBeTruthy();
    exactReads([treePath, listPath, '/datasets/' + firstId, treePath, listPath]);
  });

  it('makes the exact explanation available on focus and on hover without additional reads', async () => {
    pages = [list([first])];
    trees = [returnedTree([[first, false]])];
    const focusView = renderPage();
    await screen.findByText(first.full_name, { exact: true });
    const focused = within(rowOf(first.full_name)).getByText(status, { exact: true });
    expect(focused.tabIndex).toBe(0);
    await act(async () => { focused.focus(); });
    expect(document.activeElement).toBe(focused);
    const focusedTip = await screen.findByRole('tooltip');
    expect(focusedTip.textContent).toBe(explanation);
    expect(focused.getAttribute('aria-describedby')).toBe(focusedTip.id);
    noSql(rowOf(first.full_name));
    exactReads([treePath, listPath]);
    focusView.unmount();

    const hoverView = renderPage();
    await screen.findByText(first.full_name, { exact: true });
    const hovered = within(rowOf(first.full_name)).getByText(status, { exact: true });
    expect(hovered.tabIndex).toBe(0);
    fireEvent.mouseEnter(hovered);
    const hoveredTip = await screen.findByRole('tooltip');
    expect(hoveredTip.textContent).toBe(explanation);
    expect(hovered.getAttribute('aria-describedby')).toBe(hoveredTip.id);
    noSql(rowOf(first.full_name));
    exactReads([treePath, listPath, treePath, listPath]);
    hoverView.unmount();
  });

  it('preserves other string action tags without labeling ambiguous or additional actions as discover-only', async () => {
    const values = [
      ['discover', 'query', 'export'], ['discover', 'export'], ['discover', 'write'],
      ['discover', 'manage'], ['discover', 'discover'], ['discover', 'future_action'],
      ['discover', 'QUERY'], [],
    ];
    const rows = values.map((actions, index) => projected(index, actions));
    pages = [list(rows)];
    trees = [returnedTree(rows.map((row, index) => [row, index === 0] as const))];
    renderPage();
    await screen.findByText(rows[0]?.full_name ?? '', { exact: true });
    noAdvice();
    for (const [index, actions] of values.entries()) {
      const value = rows[index];
      if (!value) throw new Error('Missing synthetic string-action row');
      const row = rowOf(value.full_name);
      for (const action of new Set(actions)) {
        expect(within(row).getAllByText(action, { exact: true })).toHaveLength(actions.filter(item => item === action).length);
      }
      if (actions.includes('query')) {
        expect(within(row).getByRole('button', { name: '在 SQL 控制台打开' })).toBeTruthy();
      } else noSql(row);
    }
    exactReads([treePath, listPath]);
  });

  it('keeps missing non-array and non-string action projections neutral without losing the other row fields', async () => {
    const values: unknown[] = [undefined, null, 'discover', { action: 'discover' }, ['discover', null]];
    const rows = values.map((actions, index) => projected(index, actions));
    pages = [list(rows)];
    trees = [returnedTree(rows.map(row => [row, false] as const))];
    const absent = rows[0];
    if (!absent) throw new Error('Missing synthetic absent-key row');
    expect(Object.hasOwn(absent, 'my_actions')).toBe(false);
    renderPage();
    await screen.findByText(rows[0]?.full_name ?? '', { exact: true });
    noAdvice();
    const header = screen.getByRole('columnheader', { name: text => text === '我的权限' });
    if (!(header instanceof HTMLTableCellElement)) throw new Error('Expected the original actions column header');
    for (const value of rows) {
      const row = rowOf(value.full_name);
      const actionsCell = within(row).getAllByRole('cell')[header.cellIndex];
      expect(actionsCell?.textContent).toBe('—');
      expect(within(row).getByText(value.label, { exact: true })).toBeTruthy();
      expect(within(row).getByText('合成目录负责人', { exact: true })).toBeTruthy();
      expect(within(row).queryByText('discover', { exact: true })).toBeNull();
      noSql(row);
    }
    exactReads([treePath, listPath]);
  });

  it('does not infer discover-only from the global SQL feature API-only rows or a failed query tree', async () => {
    const cases = ['feature', 'api-only', 'tree-failure'] as const;
    for (const [index, mode] of cases.entries()) {
      fake.me = member(mode !== 'feature');
      const row: DatasetRead = mode === 'api-only' ? {
        ...queryable, kind: 'api', storage: null, origin: 'endpoint', api_only: true,
        space: 'crm', full_name: 'crm.queryable_file',
        source: { id: '00000000-0000-4000-8000-000000000300', key: 'crm', name: '合成接口源', lifecycle: 'enabled' },
        freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false },
      } : queryable;
      pages = [list([row])];
      trees = [returnedTree([[row, mode !== 'api-only']])];
      treeReads = 0;
      pageReads = 0;
      treeFailure = mode === 'tree-failure' ? new Error('Synthetic query tree unavailable') : null;
      const view = renderPage();
      await screen.findByText(row.full_name, { exact: true });
      noAdvice();
      const rendered = rowOf(row.full_name);
      expect(within(rendered).getByText('query', { exact: true })).toBeTruthy();
      if (mode === 'tree-failure') {
        await screen.findByRole('button', { name: /^重 ?试$/ });
        expect(within(rendered).getByRole('button', { name: '在 SQL 控制台打开' })).toBeTruthy();
      } else noSql(rendered);
      exactReads(Array.from({ length: index + 1 }, () => [treePath, listPath]).flat());
      view.unmount();
    }
  });

  it('does not invent a notice while the original list is pending or after a successful empty list', async () => {
    pages = [list([])];
    trees = [returnedTree([])];
    const response = pending<DatasetList>();
    waitingList = response.promise;
    renderPage();
    await waitFor(() => exactReads([treePath, listPath]));
    noAdvice();
    expect(screen.queryByRole('button', { name: '在 SQL 控制台打开' })).toBeNull();
    await act(async () => { response.resolve(list([])); });
    await screen.findByText('还没有可访问的数据集', { exact: true });
    noAdvice();
    exactReads([treePath, listPath]);
  });

  it('does not fabricate per-row advice for an empty filter or a failed original list GET', async () => {
    pages = [list([])];
    trees = [returnedTree([])];
    const filtered = renderPage('/catalog?q=missing');
    await screen.findByText('没有符合条件的数据集', { exact: true });
    noAdvice();
    expect(screen.queryByRole('button', { name: '在 SQL 控制台打开' })).toBeNull();
    exactReads([treePath, filteredPath]);
    filtered.unmount();

    listFailure = new Error('Synthetic catalog list unavailable');
    const failed = renderPage();
    await screen.findByRole('button', { name: /^重 ?试$/ });
    noAdvice();
    expect(screen.queryByRole('button', { name: '在 SQL 控制台打开' })).toBeNull();
    exactReads([treePath, filteredPath, treePath, listPath]);
    failed.unmount();
  });
});
