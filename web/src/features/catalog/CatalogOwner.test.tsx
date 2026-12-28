import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, RouterProvider, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import { createAppRouter } from '../../app/router';
import { SessionProvider, useSession } from '../../app/session';
import type { Me } from '../../app/session';
import { Catalog } from './Catalog';
import { Dataset } from './Dataset';

type DatasetRead = components['schemas']['DatasetRead'];
type DatasetDetail = components['schemas']['DatasetDetail'];
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));

const OWNER = '00000000-0000-4000-8000-0000000000ab';
const OTHER_OWNER = '00000000-0000-4000-8000-0000000000cd';
const TENANT = '00000000-0000-4000-8000-0000000000ef';
const OWNER_NAME = '同名合成成员';
const VIEW_OWNER = '查看此人负责的数据集';
const MINE = '只看我的';
const CLEAR_OWNER = '清除负责人筛选';
const INVALID = '负责人筛选无效，请清除后重新选择。';
function dataset(index: number, ownerId = OWNER, ownerName = OWNER_NAME): DatasetRead {
  const name = 'orders_' + String(index).padStart(2, '0');
  return {
    id: '00000000-0000-4000-8000-' + String(index).padStart(12, '0'),
    space: 'raw', name, full_name: 'raw.' + name, label: '合成订单',
    description: '普通合成目录记录', row_meaning: '每行一笔虚构订单',
    kind: 'lake', storage: 'file_snapshot', origin: 'upload', source: null,
    primary_key: [], required_filters: [], api_only: false,
    owner: { id: ownerId, name: ownerName }, row_estimate: 1, large_table: false,
    freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false },
    quality_status: 'warn', schema_drift: null, upstream_deleted: false,
    my_actions: ['discover', 'query'],
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  };
}
const records = [
  ...Array.from({ length: 21 }, (_, index) => dataset(index + 1)),
  dataset(22, OTHER_OWNER), dataset(23, OWNER, ''), dataset(24, '', ''),
  ...Array.from({ length: 22 }, (_, index) => dataset(index + 25, OTHER_OWNER)),
];
function detail(row: DatasetRead): DatasetDetail {
  return { ...row, columns: [], policy_version: null, source_config_version: null };
}
function member(): Me {
  return {
    user: { id: OWNER, name: '当前登录合成成员', email: 'owner-filter@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '普通合成机构' },
    features: ['df.catalog.view'],
    deployment: { mode: 'single', tier: 2, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
let me: Me;
let visible: DatasetRead[];
let unexpected: string[];
const detailResponses = new Map<string, unknown>();
function requiredRecord(index: number): DatasetRead {
  const row = records[index];
  if (row === undefined) throw new Error('Missing normal owner-filter fixture');
  return row;
}
function allowedGet(path: string): boolean {
  return path === '/me' || path === '/jobs?mine=true&status=running&limit=1' ||
    path === '/notifications?unread=true&limit=1' || path === '/catalog/tree?purpose=query' ||
    path.startsWith('/datasets?') || records.some(row => path === '/datasets/' + row.id);
}
beforeEach(() => {
  me = member(); visible = [...records]; unexpected = []; detailResponses.clear();
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method !== 'GET' || !allowedGet(path)) {
      unexpected.push(method + ' ' + path);
      throw new Error('Only the fixed ordinary metadata GET requests are allowed');
    }
    if (path === '/me') return me;
    if (path.startsWith('/jobs?')) return { items: [], total: 0 };
    if (path.startsWith('/notifications?')) return { items: [], total: 0, unread_count: 0 };
    if (path === '/catalog/tree?purpose=query') return { spaces: [] };
    if (path.startsWith('/datasets?')) {
      const query = new URLSearchParams(path.slice(path.indexOf('?') + 1));
      const q = query.get('q') ?? '', kind = query.get('kind'), space = query.get('space');
      const quality = query.get('quality_status'), owner = query.get('owner_id');
      const selected = visible.filter(row =>
        (!q || row.full_name.includes(q) || row.label.includes(q) || row.description.includes(q)) &&
        (!kind || row.kind === kind) && (!space || row.space === space) &&
        (!quality || row.quality_status === quality) &&
        (!owner || row.owner.id.toLowerCase() === owner.toLowerCase()));
      const offset = Number(query.get('offset') ?? '0'), limit = Number(query.get('limit') ?? '20');
      const out: components['schemas']['DatasetList'] = {
        items: selected.slice(offset, offset + limit), total: selected.length,
      };
      return out;
    }
    const id = path.slice('/datasets/'.length);
    if (detailResponses.has(id)) return detailResponses.get(id);
    const row = records.find(item => item.id === id);
    if (row === undefined) throw new Error('Missing normal detail fixture');
    return detail(row);
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && allowedGet(path))).toBe(true);
  expect(fake.request.mock.calls.filter(([method]) => method !== 'GET')).toHaveLength(0);
  const keys = new Set(['limit', 'offset', 'q', 'kind', 'sort', 'space', 'quality_status', 'owner_id']);
  for (const [, path] of listCalls()) {
    const query = new URLSearchParams(path.split('?')[1]);
    expect([...query.keys()].every(key => keys.has(key))).toBe(true);
    expect(query.getAll('owner_id').length).toBeLessThanOrEqual(1);
  }
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const location = useLocation(), navigate = useNavigate();
  const { me: current, refresh } = useSession();
  return <>
    <output data-testid="owner-location">{location.pathname + location.search}</output>
    <output data-testid="owner-user">{current.user.id}</output>
    <button onClick={() => { void navigate(-1); }}>返回负责人筛选</button>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(entry: string): void {
  render(<MemoryRouter initialEntries={[entry]}><SessionProvider><Tools /><Routes>
    <Route path="/catalog" element={<Catalog />} />
    <Route path="/datasets/:id" element={<Dataset />} />
  </Routes></SessionProvider></MemoryRouter>);
}
function params(): Record<string, string> {
  const value = screen.getByTestId('owner-location').textContent ?? '';
  const question = value.indexOf('?');
  return Object.fromEntries(new URLSearchParams(question < 0 ? '' : value.slice(question + 1)));
}
function listCalls(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/datasets?'));
}
function lastListParams(): Record<string, string> {
  const path = listCalls().at(-1)?.[1];
  if (path === undefined) throw new Error('Expected a normal dataset list request');
  return Object.fromEntries(new URLSearchParams(path.slice(path.indexOf('?') + 1)));
}
function names(): string[] {
  return within(screen.getByRole('table')).getAllByRole('link')
    .filter(link => /\/datasets\//.test(link.getAttribute('href') ?? ''))
    .map(link => {
      const name = link.textContent?.match(/raw\.orders_\d+/)?.[0];
      if (name === undefined) throw new Error('Expected an ordinary dataset row name');
      return name;
    });
}
function row(name: string): HTMLElement {
  const value = screen.getByText(name, { exact: true }).closest('tr');
  if (value === null) throw new Error('Missing normal catalog row');
  return value;
}
function overviewOwner(): HTMLElement {
  const value = screen.getByText('负责人', { exact: true }).closest('tr');
  if (value === null) throw new Error('Missing owner overview row');
  return value;
}

it('uses the real app detail route to open only the returned owner scope and can clear and return to it', async () => {
  const item = requiredRecord(0);
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/datasets/' + item.id);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await screen.findByRole('heading', { name: item.full_name });
    const owner = within(overviewOwner());
    expect(owner.getByText(OWNER_NAME, { exact: true })).toBeTruthy();
    const open = owner.getByRole('link', { name: VIEW_OWNER });
    expect(open.getAttribute('href')).toBe('/app/catalog?owner_id=' + OWNER);
    expect(listCalls()).toHaveLength(0);
    fireEvent.click(open);
    await screen.findByRole('heading', { name: '数据目录' });
    await waitFor(() => expect(lastListParams()).toEqual({ limit: '20', offset: '0', owner_id: OWNER }));
    expect(window.location.pathname + window.location.search).toBe('/app/catalog?owner_id=' + OWNER);
    await waitFor(() => expect(names()).toEqual(records.slice(0, 20).map(value => value.full_name)));
    fireEvent.click(screen.getByRole('button', { name: CLEAR_OWNER }));
    await waitFor(() => expect(lastListParams()).toEqual({ limit: '20', offset: '0' }));
    expect(window.location.pathname + window.location.search).toBe('/app/catalog');
    await act(async () => { await router.navigate(-1); });
    await waitFor(() => expect(lastListParams()).toEqual({ limit: '20', offset: '0', owner_id: OWNER }));
    expect(window.location.search).toBe('?owner_id=' + OWNER);
    await act(async () => { await router.navigate(-1); });
    await screen.findByRole('heading', { name: item.full_name });
    expect(within(overviewOwner()).getByRole('link', { name: VIEW_OWNER })).toBeTruthy();
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('opens a returned row owner while retaining ordinary filters and resetting only the offset', async () => {
  mount('/catalog?q=orders&kind=lake&space=raw&quality_status=warn&sort=-updated_at&limit=20&offset=20&view=compact');
  await screen.findByText('raw.orders_21', { exact: true });
  fireEvent.click(within(row('raw.orders_21')).getByRole('button', { name: VIEW_OWNER }));
  await waitFor(() => expect(lastListParams()).toEqual({
    limit: '20', offset: '0', q: 'orders', kind: 'lake', sort: '-updated_at',
    space: 'raw', quality_status: 'warn', owner_id: OWNER,
  }));
  expect(params()).toEqual({
    q: 'orders', kind: 'lake', space: 'raw', quality_status: 'warn',
    sort: '-updated_at', limit: '20', view: 'compact', owner_id: OWNER,
  });
  await waitFor(() => expect(names()).toEqual(records.slice(0, 20).map(value => value.full_name)));
});

it('uses the actual current member id for only-mine rather than a displayed owner or session name', async () => {
  visible = [requiredRecord(0), requiredRecord(21)];
  me = { ...member(), user: { ...member().user, name: OWNER_NAME } };
  mount('/catalog');
  await screen.findByText('raw.orders_22', { exact: true });
  fireEvent.click(screen.getByRole('button', { name: MINE }));
  await waitFor(() => expect(lastListParams().owner_id).toBe(OWNER));
  await waitFor(() => expect(names()).toEqual(['raw.orders_01']));
  expect(params()).toEqual({ owner_id: OWNER });
  expect(screen.getByText('当前筛选：由我负责', { exact: true })).toBeTruthy();
});

it('restores a valid shared owner page and history while using the server filtered total', async () => {
  const owner = OWNER.toUpperCase();
  mount('/catalog?owner_id=' + owner + '&q=orders&kind=lake&space=raw&quality_status=warn&sort=-updated_at&limit=20&offset=20&view=compact');
  await screen.findByText('raw.orders_21', { exact: true });
  await waitFor(() => expect(names()).toEqual(['raw.orders_21', 'raw.orders_23']));
  expect(screen.getByTitle('2')).toBeTruthy();
  expect(screen.queryByTitle('3')).toBeNull();
  expect(lastListParams()).toEqual({
    limit: '20', offset: '20', q: 'orders', kind: 'lake', sort: '-updated_at',
    space: 'raw', quality_status: 'warn', owner_id: owner,
  });
  fireEvent.click(screen.getByTitle('1'));
  await screen.findByText('raw.orders_01', { exact: true });
  await waitFor(() => expect(names()).toEqual(records.slice(0, 20).map(value => value.full_name)));
  expect(params().owner_id).toBe(owner); expect(params().offset).toBe('0');
  fireEvent.click(screen.getByRole('button', { name: '返回负责人筛选' }));
  await screen.findByText('raw.orders_21', { exact: true });
  await waitFor(() => expect(names()).toEqual(['raw.orders_21', 'raw.orders_23']));
  expect(lastListParams().owner_id).toBe(owner); expect(lastListParams().offset).toBe('20');
});

it('clears only the owner choice and page offset while keeping the other shared URL values', async () => {
  mount('/catalog?owner_id=' + OWNER + '&q=orders&kind=lake&space=raw&quality_status=warn&sort=-updated_at&limit=20&offset=20&view=compact');
  await screen.findByText('raw.orders_21', { exact: true });
  fireEvent.click(screen.getByRole('button', { name: CLEAR_OWNER }));
  await screen.findByText('raw.orders_01', { exact: true });
  expect(screen.getByTitle('3')).toBeTruthy();
  expect(params()).toEqual({
    q: 'orders', kind: 'lake', space: 'raw', quality_status: 'warn',
    sort: '-updated_at', limit: '20', view: 'compact',
  });
  expect(lastListParams()).toEqual({
    limit: '20', offset: '0', q: 'orders', kind: 'lake',
    sort: '-updated_at', space: 'raw', quality_status: 'warn',
  });
});

it('includes owner in clear-all for a genuinely empty filtered result and restores all choices on back', async () => {
  const entry = '/catalog?owner_id=' + OTHER_OWNER + '&q=missing&kind=lake&space=raw&quality_status=warn&sort=-updated_at&limit=50&offset=50&view=compact';
  mount(entry);
  fireEvent.click(await screen.findByRole('button', { name: '清除筛选' }));
  await screen.findByText('raw.orders_01', { exact: true });
  expect(params()).toEqual({ sort: '-updated_at', limit: '50', view: 'compact' });
  expect(lastListParams()).toEqual({ limit: '50', offset: '0', sort: '-updated_at' });
  fireEvent.click(screen.getByRole('button', { name: '返回负责人筛选' }));
  await screen.findByRole('button', { name: '清除筛选' });
  expect(params()).toEqual(Object.fromEntries(new URLSearchParams(entry.split('?')[1])));
  expect(lastListParams().owner_id).toBe(OTHER_OWNER);
});

it('does not conflate two returned owners with the same name when opening a catalog row', async () => {
  visible = [requiredRecord(0), requiredRecord(21)];
  mount('/catalog');
  await screen.findByText('raw.orders_22', { exact: true });
  expect(within(row('raw.orders_01')).getByText(OWNER_NAME, { exact: true })).toBeTruthy();
  expect(within(row('raw.orders_22')).getByText(OWNER_NAME, { exact: true })).toBeTruthy();
  fireEvent.click(within(row('raw.orders_22')).getByRole('button', { name: VIEW_OWNER }));
  await waitFor(() => expect(lastListParams().owner_id).toBe(OTHER_OWNER));
  await waitFor(() => expect(names()).toEqual(['raw.orders_22']));
  expect(screen.getByText('当前筛选：由' + OWNER_NAME + '负责', { exact: true })).toBeTruthy();
});

it('does not invent a name for an empty returned owner name but can follow its valid returned id', async () => {
  visible = [requiredRecord(22)];
  mount('/catalog');
  await screen.findByText('raw.orders_23', { exact: true });
  const owner = within(row('raw.orders_23'));
  expect(owner.getByText('未返回负责人姓名', { exact: true })).toBeTruthy();
  expect(owner.queryByText(me.user.name, { exact: true })).toBeNull();
  fireEvent.click(owner.getByRole('button', { name: VIEW_OWNER }));
  await waitFor(() => expect(lastListParams().owner_id).toBe(OWNER));
  await waitFor(() => expect(names()).toEqual(['raw.orders_23']));
});

it('does not offer a person scope from a returned owner without a valid id', async () => {
  visible = [{ ...requiredRecord(0), owner: { id: '', name: '已返回普通文字' } }];
  mount('/catalog');
  await screen.findByText('raw.orders_01', { exact: true });
  expect(within(row('raw.orders_01')).getByText('已返回普通文字', { exact: true })).toBeTruthy();
  expect(within(row('raw.orders_01')).queryByRole('button', { name: VIEW_OWNER })).toBeNull();
  expect(lastListParams()).toEqual({ limit: '20', offset: '0' });
});

it('keeps a missing owner detail explicitly unreturned without fabricating a person link', async () => {
  const item = requiredRecord(0);
  const body: Record<string, unknown> = { ...detail(item) };
  delete body.owner; detailResponses.set(item.id, body);
  mount('/datasets/' + item.id);
  await screen.findByRole('heading', { name: item.full_name });
  expect(within(overviewOwner()).getByText('未返回负责人', { exact: true })).toBeTruthy();
  expect(within(overviewOwner()).queryByRole('link', { name: VIEW_OWNER })).toBeNull();
  expect(listCalls()).toHaveLength(0);
});

it('does not use a mismatching detail response as the source of an owner navigation action', async () => {
  const requested = requiredRecord(0), returned = requiredRecord(1);
  detailResponses.set(requested.id, detail(returned));
  mount('/datasets/' + requested.id);
  await screen.findByRole('heading', { name: returned.full_name });
  expect(screen.queryByRole('link', { name: VIEW_OWNER })).toBeNull();
  expect(screen.queryByText(OWNER_NAME, { exact: true })).toBeNull();
  expect(listCalls()).toHaveLength(0);
});

it('shows a valid owner filter without looking up or guessing a matching member name', async () => {
  visible = [];
  mount('/catalog?owner_id=' + OTHER_OWNER);
  await screen.findByText('当前筛选：按负责人', { exact: true });
  await screen.findByText('没有符合条件的数据集', { exact: true });
  expect(lastListParams()).toEqual({ limit: '20', offset: '0', owner_id: OTHER_OWNER });
  expect(screen.queryByText(OWNER_NAME, { exact: true })).toBeNull();
});

it('preserves the original no-owner default request exactly', async () => {
  mount('/catalog');
  await screen.findByText('raw.orders_01', { exact: true });
  expect(listCalls()).toHaveLength(1);
  expect(listCalls()[0]?.[1]).toBe('/datasets?limit=20&offset=0');
  expect(screen.queryByRole('button', { name: CLEAR_OWNER })).toBeNull();
});

it('preserves the original no-owner composite request bytes and URL state', async () => {
  mount('/catalog?q=orders&kind=lake&space=raw&quality_status=warn&sort=-updated_at&limit=20&offset=20&view=compact');
  await screen.findByText('raw.orders_21', { exact: true });
  expect(listCalls()).toHaveLength(1);
  expect(listCalls()[0]?.[1]).toBe('/datasets?limit=20&offset=20&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn');
  expect(params()).toEqual({
    q: 'orders', kind: 'lake', space: 'raw', quality_status: 'warn',
    sort: '-updated_at', limit: '20', offset: '20', view: 'compact',
  });
});

it.each([
  ['empty', 'owner_id='],
  ['malformed', 'owner_id=not-a-member-id'],
  ['duplicate', 'owner_id=' + OWNER + '&owner_id=' + OWNER],
  ['different duplicate', 'owner_id=' + OWNER + '&owner_id=' + OTHER_OWNER],
])('refuses an %s owner deep link instead of silently requesting the global list', async (_label, scope) => {
  mount('/catalog?' + scope + '&q=orders&sort=-updated_at&limit=50&offset=50&view=compact');
  await screen.findByText(INVALID, { exact: true });
  await waitFor(() => expect(fake.request).toHaveBeenCalledWith(
    'GET', '/catalog/tree?purpose=query', expect.objectContaining({ signal: expect.anything() }),
  ));
  expect(listCalls()).toHaveLength(0);
  expect(screen.queryByText('raw.orders_01', { exact: true })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: CLEAR_OWNER }));
  await screen.findByText('raw.orders_01', { exact: true });
  expect(params()).toEqual({ q: 'orders', sort: '-updated_at', limit: '50', view: 'compact' });
  expect(lastListParams()).toEqual({ limit: '50', offset: '0', q: 'orders', sort: '-updated_at' });
});

it.each(['user', 'tenant'] as const)('does not guess only-mine when the current %s id is absent', async subject => {
  const original = member();
  me = subject === 'user' ? { ...original, user: { ...original.user, id: '' } } :
    { ...original, tenant: { ...original.tenant, id: '' } };
  mount('/catalog');
  await screen.findByText('raw.orders_01', { exact: true });
  expect(screen.queryByRole('button', { name: MINE })).toBeNull();
  expect(lastListParams()).toEqual({ limit: '20', offset: '0' });
});

it('uses a newly returned current member id only when the person explicitly chooses only-mine again', async () => {
  visible = [requiredRecord(0), requiredRecord(21)];
  mount('/catalog');
  await screen.findByText('raw.orders_22', { exact: true });
  fireEvent.click(screen.getByRole('button', { name: MINE }));
  await waitFor(() => expect(lastListParams().owner_id).toBe(OWNER));
  await waitFor(() => expect(names()).toEqual(['raw.orders_01']));
  me = { ...member(), user: { ...member().user, id: OTHER_OWNER, name: OWNER_NAME } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(screen.getByTestId('owner-user').textContent).toBe(OTHER_OWNER));
  fireEvent.click(screen.getByRole('button', { name: MINE }));
  await waitFor(() => expect(lastListParams().owner_id).toBe(OTHER_OWNER));
  await waitFor(() => expect(names()).toEqual(['raw.orders_22']));
});
