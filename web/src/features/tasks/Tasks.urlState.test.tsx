import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { Me } from '../../app/session';
import { Tasks } from './Tasks';
import type { Job, Jobs } from './workModel';

const mock = vi.hoisted(() => ({
  timezone: 'Asia/Shanghai',
  request: vi.fn<(method: string, path: string, options?: ClientModule.RequestOptions) => Promise<unknown>>(),
  fetch: vi.fn(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: mock.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: { ...ME, timezone: mock.timezone } }),
}));

const USER = '71000000-0000-4000-8000-000000000001';
const TENANT = '71000000-0000-4000-8000-000000000002';
const TARGET = '71000000-0000-4000-8000-000000000003';
const OTHER_TARGET = '71000000-0000-4000-8000-000000000004';
const ME: Me = {
  user: { id: USER, name: 'C71 ordinary reader', email: 'c71@synthetic.invalid', identity: 'member' },
  tenant: { id: TENANT, name: 'C71 synthetic tenant' },
  session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 3600 },
  deployment: { mode: 'single', tier: 1, worker: true, lake_enabled: false, proxy_enabled: false, push_enabled: false, phase_features: [] },
  features: [],
  limits: {
    web: { max_rows: 200, timeout_seconds: 30 },
    sql: { max_rows: 200, timeout_seconds: 30 },
    export: { max_rows: 200, timeout_seconds: 30 },
  },
  notices: [], timezone: 'Asia/Shanghai', week_start: 'monday',
  versions: { app: '1.0.0' }, zens: { web_url: 'https://synthetic.invalid' },
  ai: { enabled: false, provider: 'none', model: null },
};
const DEFAULT = '/jobs?mine=true&limit=30&offset=0';
const FROM = '2026-02-01T00:15:00.000+08:00';
const TO = '2026-02-01T02:30:00.000+08:00';
const INVALID = '任务链接筛选无效，请修改筛选后查询或清除链接筛选。';

function job(ordinal: number, target = TARGET, at = '2026-01-31T16:35:00Z'): Job {
  return {
    id: '71000000-0000-4000-8000-' + String(ordinal + 100).padStart(12, '0'),
    kind: 'source_discovery', kind_label: '数据源发现', target: { type: 'source', id: target },
    status: 'done', attempts: 1, max_attempts: 4, run_at: at, started_at: at,
    finished_at: new Date(Date.parse(at) + 1000).toISOString(),
    progress: null, result: null, last_error: '', requested_by: USER,
    cancelable: false, result_link: null, export_id: null,
  };
}
const ROWS = Array.from({ length: 31 }, (_, index) => job(index + 1));
const LAST = ROWS[30];
if (LAST === undefined) throw new Error('Missing fixed second-page fixture');
const FIRST_PAGE: Jobs = { items: ROWS.slice(0, 30), total: 31 };
const SECOND_PAGE: Jobs = { items: [LAST], total: 31 };

// These are fixed response maps, not a second implementation of server filtering.
function listPath(page: 1 | 2, from = FROM, to = TO, target = TARGET): string {
  return '/jobs?' + new URLSearchParams({
    mine: 'true', limit: '30', offset: page === 1 ? '0' : '30',
    status: 'done', kind: 'source_discovery', target_id: target, from, to,
  }).toString();
}
function sharedPath(page: 1 | 2, from = FROM, to = TO, target = TARGET): string {
  const params = new URLSearchParams({
    status: 'done', kind: 'source_discovery', target_id: target, from, to,
  });
  if (page === 2) params.set('page', '2');
  return '/tasks?' + params.toString();
}
type Reply = Job | Jobs | Promise<Job | Jobs>;
function install(replies: Record<string, Reply> = {}): void {
  const fixed: Record<string, Reply> = { [DEFAULT]: FIRST_PAGE, ...replies };
  mock.request.mockReset();
  mock.request.mockImplementation((method, path) => {
    if (method === 'GET' && Object.hasOwn(fixed, path)) {
      return Promise.resolve(fixed[path]).then(value => structuredClone(value));
    }
    return Promise.reject(new Error('Unexpected ordinary in-memory task read'));
  });
}
function expectReads(paths: readonly string[]): void {
  expect(mock.request.mock.calls.map(([method, path]) => [method, path])).toEqual(paths.map(path => ['GET', path]));
}
function current(): string {
  return screen.getByLabelText('当前任务链接').textContent ?? '';
}
function currentParams(): Record<string, string> {
  return Object.fromEntries(new URLSearchParams(current().split('?')[1] ?? ''));
}
function Navigation(): ReactElement {
  const location = useLocation();
  const nav = useNavigate();
  return <div>
    <output aria-label="当前任务链接">{location.pathname + location.search}</output>
    <output aria-label="任务历史键">{location.key}</output>
    <button onClick={() => { void nav(-1); }}>历史后退</button>
    <button onClick={() => { void nav(1); }}>历史前进</button>
  </div>;
}
function mount(entry = '/tasks', previous?: string): ReturnType<typeof render> {
  const history = previous === undefined ? [entry] : [previous, entry];
  return render(<ConfigProvider theme={{ token: { motion: false } }}>
    <MemoryRouter initialEntries={history} initialIndex={history.length - 1}>
      <Navigation />
      <Routes><Route path="/tasks" element={<Tasks />} /></Routes>
    </MemoryRouter>
  </ConfigProvider>);
}
function edit(label: string, value: string): void {
  fireEvent.change(screen.getByRole('textbox', { name: label }), { target: { value } });
}
function timeEdit(label: string, value: string): void {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
async function choose(label: string, option: string): Promise<void> {
  fireEvent.mouseDown(screen.getByRole('combobox', { name: label }));
  fireEvent.click(await screen.findByText(option, { selector: '.ant-select-item-option-content' }));
}
async function applyFilters(): Promise<void> {
  await choose('状态', '成功');
  await choose('任务类型', '数据源发现');
  edit('对象 UUID', TARGET);
  timeEdit('开始时间', '2026-02-01T00:15');
  timeEdit('结束时间', '2026-02-01T02:30');
}
function expectControls(from = '2026-02-01T00:15', to = '2026-02-01T02:30', target = TARGET): void {
  expect((screen.getByRole('textbox', { name: '对象 UUID' }) as HTMLInputElement).value).toBe(target);
  expect((screen.getByLabelText('开始时间') as HTMLInputElement).value).toBe(from);
  expect((screen.getByLabelText('结束时间') as HTMLInputElement).value).toBe(to);
  expect(screen.getByRole('combobox', { name: '状态' }).closest('.ant-select')?.textContent).toContain('成功');
  expect(screen.getByRole('combobox', { name: '任务类型' }).closest('.ant-select')?.textContent).toContain('数据源发现');
}
async function pageTwo(): Promise<void> {
  fireEvent.click(await screen.findByTitle('2'));
  await waitFor(() => expect(screen.getByTitle('2').classList.contains('ant-pagination-item-active')).toBe(true));
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

beforeEach(() => {
  mock.timezone = 'Asia/Shanghai';
  mock.fetch.mockReset();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  install();
  vi.stubGlobal('fetch', mock.fetch);
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, media: '', onchange: null,
    addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  vi.stubGlobal('ResizeObserver', class {
    observe = vi.fn();
    unobserve = vi.fn();
    disconnect = vi.fn();
  });
});
afterEach(() => {
  cleanup();
  expect(mock.fetch).not.toHaveBeenCalled();
  expect(mock.request.mock.calls.every(([method, path]) => method === 'GET' &&
    (path.startsWith('/jobs?mine=true&limit=30&offset=') || path === '/jobs/' + LAST.id))).toBe(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('restores a directly shared second page and its applied controls without an unfiltered read', async () => {
  const page = listPath(2);
  install({ [page]: SECOND_PAGE });
  mount(sharedPath(2));
  await waitFor(() => expectReads([page]));
  expect(await screen.findAllByText('数据源发现', { selector: 'td' })).toHaveLength(1);
  expectControls();
  expect(screen.getByTitle('2').classList.contains('ant-pagination-item-active')).toBe(true);
  expect(currentParams()).toEqual({
    status: 'done', kind: 'source_discovery', target_id: TARGET, from: FROM, to: TO, page: '2',
  });
  expect(current()).toContain('%2B08%3A00');
});

it('keeps explicit draft application pagination and detail history on the same mine list', async () => {
  const first = listPath(1), second = listPath(2), detail = '/jobs/' + LAST.id;
  install({ [first]: FIRST_PAGE, [second]: SECOND_PAGE, [detail]: LAST });
  mount();
  await waitFor(() => expectReads([DEFAULT]));
  await applyFilters();
  expectReads([DEFAULT]);
  expect(current()).toBe('/tasks');
  fireEvent.click(screen.getByRole('button', { name: '查询任务' }));
  await waitFor(() => expectReads([DEFAULT, first]));
  expectControls();
  expect(currentParams()).toEqual({
    status: 'done', kind: 'source_discovery', target_id: TARGET, from: FROM, to: TO,
  });
  const appliedKey = screen.getByLabelText('任务历史键').textContent;
  fireEvent.click(screen.getByRole('button', { name: '查询任务' }));
  expectReads([DEFAULT, first]);
  expect(screen.getByLabelText('任务历史键').textContent).toBe(appliedKey);
  edit('对象 UUID', OTHER_TARGET);
  expectReads([DEFAULT, first]);
  await pageTwo();
  await waitFor(() => expectReads([DEFAULT, first, second]));
  expect((screen.getByRole('textbox', { name: '对象 UUID' }) as HTMLInputElement).value).toBe(OTHER_TARGET);
  const shared = current();
  fireEvent.click(await screen.findByRole('button', { name: /^详\s*情$/ }));
  let dialog = await screen.findByRole('dialog', { name: '任务详情' });
  expect(await within(dialog).findByText(LAST.id)).toBeTruthy();
  expectReads([DEFAULT, first, second, detail]);
  expect(currentParams()).toEqual({
    status: 'done', kind: 'source_discovery', target_id: TARGET, from: FROM, to: TO, page: '2', job: LAST.id,
  });
  fireEvent.click(within(dialog).getByRole('button', { name: /^Close$/ }));
  await waitFor(() => expect(current()).toBe(shared));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '任务详情' })).toBeNull());
  expectReads([DEFAULT, first, second, detail]);
  fireEvent.click(screen.getByRole('button', { name: '历史后退' }));
  dialog = await screen.findByRole('dialog', { name: '任务详情' });
  expect(await within(dialog).findByText(LAST.id)).toBeTruthy();
  expectReads([DEFAULT, first, second, detail, detail]);
  expect(currentParams().page).toBe('2');
  fireEvent.click(screen.getByRole('button', { name: '历史前进' }));
  await waitFor(() => expect(current()).toBe(shared));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '任务详情' })).toBeNull());
  expectReads([DEFAULT, first, second, detail, detail]);
  expectControls('2026-02-01T00:15', '2026-02-01T02:30', OTHER_TARGET);
  expect(screen.queryByRole('button', { name: /^取消任务$/ })).toBeNull();
});

it('reopens the same applied link in a fresh mount and retains the original bare job link', async () => {
  const page = listPath(2);
  install({ [page]: SECOND_PAGE, ['/jobs/' + LAST.id]: LAST });
  let view = mount(sharedPath(2));
  await waitFor(() => expectReads([page]));
  expectControls();
  const copied = current();
  view.unmount();
  install({ [page]: SECOND_PAGE, ['/jobs/' + LAST.id]: LAST });
  view = mount(copied);
  await waitFor(() => expectReads([page]));
  expectControls();
  expect(current()).toBe(copied);
  view.unmount();
  install({ ['/jobs/' + LAST.id]: LAST });
  mount('/tasks?job=' + LAST.id);
  const dialog = await screen.findByRole('dialog', { name: '任务详情' });
  expect(await within(dialog).findByText(LAST.id)).toBeTruthy();
  await waitFor(() => expect(mock.request).toHaveBeenCalledTimes(2));
  expect(mock.request.mock.calls.map(([method, path]) => [method, path])).toEqual(
    expect.arrayContaining([['GET', DEFAULT], ['GET', '/jobs/' + LAST.id]]),
  );
  expect(currentParams()).toEqual({ job: LAST.id });
});

it('preserves an unedited explicit New York offset through pagination and a new manual application', async () => {
  mock.timezone = 'America/New_York';
  const from = '2026-11-01T01:30:00.000-04:00', to = '2026-11-01T01:45:00.000-04:00';
  const first = listPath(1, from, to), second = listPath(2, from, to);
  const rows = Array.from({ length: 31 }, (_, index) => job(index + 1, TARGET, '2026-11-01T05:35:00Z'));
  install({
    [first]: { items: rows.slice(0, 30), total: 31 },
    [second]: { items: rows.slice(30), total: 31 },
  });
  mount(sharedPath(1, from, to));
  await waitFor(() => expectReads([first]));
  expectControls('2026-11-01T01:30', '2026-11-01T01:45');
  await pageTwo();
  await waitFor(() => expectReads([first, second]));
  expect(currentParams().from).toBe(from);
  expect(currentParams().to).toBe(to);
  fireEvent.click(screen.getByRole('button', { name: '查询任务' }));
  await waitFor(() => expectReads([first, second, first]));
  expect(currentParams()).toEqual({
    status: 'done', kind: 'source_discovery', target_id: TARGET, from, to,
  });
  expectControls('2026-11-01T01:30', '2026-11-01T01:45');
});

it('holds malformed duplicate and out of range link values until an explicit clear', async () => {
  const invalid = [
    'status=', 'status=unlisted', 'status=done&status=done',
    'kind=', 'kind=unlisted', 'kind=source_discovery&kind=source_discovery',
    'target_id=not-a-uuid', 'target_id=' + TARGET + '%0A',
    'from=2026-02-30T00%3A00%3A00Z', 'to=2026-02-01T02%3A30',
    'from=' + encodeURIComponent(TO) + '&to=' + encodeURIComponent(FROM),
    'page=0', 'page=01', 'page=3335', 'page=2&page=2',
    'mine=false', 'job=not-a-uuid', 'extra=ordinary',
  ];
  for (const search of invalid) {
    install();
    const view = mount('/tasks?' + search);
    expect(await screen.findByText(INVALID)).toBeTruthy();
    expectReads([]);
    expect((screen.getByRole('button', { name: /^刷\s*新$/ }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole('dialog', { name: '任务详情' })).toBeNull();
    view.unmount();
  }
  install();
  mount('/tasks?page=3335');
  expect(await screen.findByText(INVALID)).toBeTruthy();
  expectReads([]);
  fireEvent.click(screen.getByRole('button', { name: '清除链接筛选' }));
  await waitFor(() => expectReads([DEFAULT]));
  expect(current()).toBe('/tasks');
  expect(screen.queryByText(INVALID)).toBeNull();
});

it('repairs an invalid link through the original explicit form without a default list request', async () => {
  const first = listPath(1);
  install({ [first]: FIRST_PAGE });
  mount('/tasks?status=unlisted');
  expect(await screen.findByText(INVALID)).toBeTruthy();
  await applyFilters();
  expectReads([]);
  fireEvent.click(screen.getByRole('button', { name: '查询任务' }));
  await waitFor(() => expectReads([first]));
  expectControls();
  expect(screen.queryByText(INVALID)).toBeNull();
  expect(currentParams()).toEqual({
    status: 'done', kind: 'source_discovery', target_id: TARGET, from: FROM, to: TO,
  });
});

it('aborts a replaced mine list and ignores its late rows without reading another endpoint', async () => {
  const oldPath = listPath(1), newPath = listPath(1, FROM, TO, OTHER_TARGET);
  const late = deferred<Job | Jobs>();
  const currentJob = job(90, OTHER_TARGET);
  install({ [oldPath]: late.promise, [newPath]: { items: [currentJob], total: 1 } });
  mount(sharedPath(1), sharedPath(1, FROM, TO, OTHER_TARGET));
  await waitFor(() => expectReads([oldPath]));
  const signal = mock.request.mock.calls[0]?.[2]?.signal;
  expect(signal?.aborted).toBe(false);
  edit('对象 UUID', '71000000-0000-4000-8000-000000000005');
  expectReads([oldPath]);
  fireEvent.click(screen.getByRole('button', { name: '历史后退' }));
  await waitFor(() => expectReads([oldPath, newPath]));
  expect(signal?.aborted).toBe(true);
  expect(await screen.findByText('source:' + OTHER_TARGET)).toBeTruthy();
  expect((screen.getByRole('textbox', { name: '对象 UUID' }) as HTMLInputElement).value).toBe(OTHER_TARGET);
  await act(async () => { late.resolve(FIRST_PAGE); await late.promise; });
  expect(screen.queryByText('source:' + TARGET)).toBeNull();
  expect(screen.getByText('source:' + OTHER_TARGET)).toBeTruthy();
  expect(currentParams().target_id).toBe(OTHER_TARGET);
  expectReads([oldPath, newPath]);
});
