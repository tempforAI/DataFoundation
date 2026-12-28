import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, RouterProvider, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import { createAppRouter } from '../../app/router';
import { SessionProvider, useSession } from '../../app/session';
import type { Me } from '../../app/session';
import type { Notification, Notifications as NotificationPage } from '../tasks/workModel';
import { Notifications } from './Notifications';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));

const USER = '00000000-0000-4000-8000-0000000000a1';
const OTHER_USER = '00000000-0000-4000-8000-0000000000a2';
const TENANT = '00000000-0000-4000-8000-0000000000b1';
const OTHER_TENANT = '00000000-0000-4000-8000-0000000000b2';
const OBJECT = '00000000-0000-4000-8000-0000000000c1';
const SELECTED_READ = '选中标为已读';
const ALL_READ = '全部已读';
const LIST_QUERY = '/notifications?unread=true&limit=30&offset=';
function member(): Me {
  return {
    user: { id: USER, name: '普通合成成员', email: 'notifications@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '普通合成机构' }, features: [],
    deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function makeNotes(count: number, prefix = '合成通知 ', base = 0): Notification[] {
  return Array.from({ length: count }, (_, index) => ({
    id: '00000000-0000-4000-8000-' + String(base + index + 1).padStart(12, '0'),
    kind: 'system', title: prefix + String(index + 1), body: '无个人信息的普通合成通知',
    link: '', ref: { type: '', id: '' }, read: false,
    created_at: new Date(Date.UTC(2026, 11, 24, 0, -index)).toISOString(),
  }));
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve: (value: T) => void = () => { throw new Error('Missing normal deferred resolver'); };
  let reject: (reason: unknown) => void = () => { throw new Error('Missing normal deferred rejection'); };
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
let me: Me;
let notes: Notification[];
let unexpected: string[];
let listReply: (path: string) => NotificationPage | Promise<NotificationPage>;
let writeReply: ((ids: string[]) => unknown | Promise<unknown>) | null;
function noteAt(index: number): Notification {
  const note = notes[index];
  if (note === undefined) throw new Error('Missing ordinary notification fixture');
  return note;
}
function readPage(path: string): NotificationPage {
  const query = new URLSearchParams(path.split('?')[1]);
  const unread = query.get('unread') === 'true';
  const offset = Number(query.get('offset') ?? '0'), limit = Number(query.get('limit') ?? '30');
  const visible = unread ? notes.filter(note => !note.read) : notes;
  return { items: visible.slice(offset, offset + limit), total: visible.length, unread_count: notes.filter(note => !note.read).length };
}
function isIdsBody(value: unknown): value is { ids: string[] } {
  return typeof value === 'object' && value !== null && Object.keys(value).length === 1 &&
    'ids' in value && Array.isArray(value.ids) && value.ids.length > 0 &&
    value.ids.every(id => typeof id === 'string' && /^00000000-0000-4000-8000-[0-9]{12}$/.test(id));
}
function pageCalls(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' &&
    path.startsWith('/notifications?') && new URLSearchParams(path.split('?')[1]).get('limit') === '30');
}
function writes(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
beforeEach(() => {
  me = member(); notes = makeNotes(31); unexpected = []; listReply = readPage; writeReply = null;
  fake.request.mockReset().mockImplementation(async (method, path, options) => {
    if (method === 'GET' && path === '/me') return me;
    if (method === 'GET' && path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
    if (method === 'GET' && path === '/notifications?unread=true&limit=1') return readPage(path);
    if (method === 'GET' && path.startsWith('/notifications?')) {
      const query = new URLSearchParams(path.split('?')[1]);
      if (query.get('limit') === '30' && query.getAll('unread').length === 1 &&
          ['true', 'false'].includes(query.get('unread') ?? '') &&
          [...query.keys()].every(key => ['unread', 'limit', 'offset'].includes(key))) return listReply(path);
    }
    if (method === 'POST' && path === '/notifications/read' && isIdsBody(options?.body)) {
      const ids = [...options.body.ids];
      if (writeReply !== null) return writeReply(ids);
      const chosen = new Set(ids);
      notes = notes.map(note => chosen.has(note.id) ? { ...note, read: true } : note);
      return undefined;
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Only fixed normal notification requests are allowed');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  for (const [method, path, options] of writes()) {
    expect(method).toBe('POST'); expect(path).toBe('/notifications/read');
    expect(isIdsBody(options?.body)).toBe(true);
    expect(options?.body).not.toHaveProperty('all');
  }
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const location = useLocation(), navigate = useNavigate();
  const { me: current, refresh } = useSession();
  return <>
    <output data-testid="notification-location">{location.pathname + location.search}</output>
    <output data-testid="notification-user">{current.tenant.id + ':' + current.user.id}</output>
    <button onClick={() => { void navigate(-1); }}>返回合成通知页</button>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(entry: string): void {
  render(<MemoryRouter initialEntries={[entry]}><SessionProvider><Tools /><Routes>
    <Route path="/notifications" element={<Notifications />} />
    <Route path="/datasets/:id" element={<p>合成对象页</p>} />
  </Routes></SessionProvider></MemoryRouter>);
}
function locationParams(): Record<string, string> {
  const value = screen.getByTestId('notification-location').textContent ?? '';
  const question = value.indexOf('?');
  return Object.fromEntries(new URLSearchParams(question < 0 ? '' : value.slice(question + 1)));
}
function checkbox(id: string): HTMLElement {
  return screen.getByRole('checkbox', { name: '选择通知 ' + id });
}
function row(title: string): HTMLElement {
  const element = screen.getByText(title, { exact: true }).closest('li');
  if (element === null) throw new Error('Missing normal notification row');
  return element;
}
function expectFrozen(): void {
  expect(screen.getByRole('button', { name: SELECTED_READ })).toHaveProperty('disabled', true);
  expect(screen.getByRole('button', { name: ALL_READ })).toHaveProperty('disabled', true);
  for (const value of screen.queryAllByRole('checkbox', { name: /^选择通知 / })) {
    expect(value).toHaveProperty('disabled', true);
  }
}
function clickFrozenWrites(): void {
  fireEvent.click(screen.getByRole('button', { name: SELECTED_READ }));
  fireEvent.click(screen.getByRole('button', { name: ALL_READ }));
}

it('recovers the unread last row through the real app route without a stale history page or automatic writes', async () => {
  const last = noteAt(30);
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/notifications?tab=archive&unread=true');
  window.history.pushState(null, '', '/app/notifications?tab=feed&unread=true&offset=30');
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await screen.findByText(last.title, { exact: true });
    expect(writes()).toHaveLength(0);
    fireEvent.click(within(row(last.title)).getByRole('button', { name: '标为已读' }));
    await screen.findByText('合成通知 1', { exact: true });
    await waitFor(() => expect(window.location.search).toBe('?tab=feed&unread=true'));
    expect(screen.queryByText(last.title, { exact: true })).toBeNull();
    expect(screen.queryByText('没有通知', { exact: true })).toBeNull();
    expect(writes()).toHaveLength(1);
    expect(writes()[0]?.[2]?.body).toEqual({ ids: [last.id] });
    expect(pageCalls().map(([, path]) => path)).toEqual([LIST_QUERY + '30', LIST_QUERY + '30', LIST_QUERY + '0']);
    await act(async () => { await router.navigate(-1); });
    await waitFor(() => expect(window.location.search).toBe('?tab=archive&unread=true'));
    await screen.findByText('合成通知 1', { exact: true });
    expect(writes()).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it.each([
  ['zero remaining', 0, 30, 0],
  ['a smaller multi-page total', 31, 90, 30],
] as const)('uses the last valid page from a fresh successful response with %s', async (_label, count, offset, expectedOffset) => {
  notes = makeNotes(count);
  mount('/notifications?unread=true&offset=' + offset + '&tab=feed');
  await waitFor(() => expect(pageCalls().map(([, path]) => path)).toEqual([
    LIST_QUERY + offset, LIST_QUERY + expectedOffset,
  ]));
  await waitFor(() => expect(locationParams()).toEqual(expectedOffset === 0
    ? { unread: 'true', tab: 'feed' } : { unread: 'true', offset: String(expectedOffset), tab: 'feed' }));
  if (count === 0) await screen.findByText('当前没有未读通知。', { exact: true });
  else await screen.findByText('合成通知 31', { exact: true });
  expect(writes()).toHaveLength(0);
});

it('does not move a still-valid middle page', async () => {
  notes = makeNotes(61);
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText('合成通知 31', { exact: true });
  expect(screen.getByTitle('2')).toBeTruthy();
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(pageCalls()).toHaveLength(1); expect(writes()).toHaveLength(0);
});

it('does not move a still-valid final page with a remaining row', async () => {
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText('合成通知 31', { exact: true });
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(pageCalls()).toHaveLength(1); expect(writes()).toHaveLength(0);
});

it('does not infer an out-of-range page merely from empty items when the returned total still contains it', async () => {
  listReply = () => ({ items: [], total: 61, unread_count: 61 });
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText('没有通知', { exact: true });
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(pageCalls()).toHaveLength(1); expect(writes()).toHaveLength(0);
});

it('does not correct a pending initial page or allow writes before its successful response', async () => {
  const pending = deferred<NotificationPage>();
  listReply = () => pending.promise;
  mount('/notifications?unread=true&offset=30&tab=feed');
  await waitFor(() => expect(pageCalls()).toHaveLength(1));
  expectFrozen(); clickFrozenWrites();
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(writes()).toHaveLength(0);
  await act(async () => { pending.resolve(readPage(LIST_QUERY + '30')); });
  await screen.findByText('合成通知 31', { exact: true });
  expect(pageCalls()).toHaveLength(1); expect(writes()).toHaveLength(0);
});

it('freezes an existing selection and all old mark controls during a same-path manual refresh', async () => {
  const first = noteAt(0), pending = deferred<NotificationPage>();
  mount('/notifications?unread=true&tab=feed');
  await screen.findByText(first.title, { exact: true });
  fireEvent.click(checkbox(first.id));
  expect(screen.getByRole('button', { name: SELECTED_READ })).toHaveProperty('disabled', false);
  listReply = () => pending.promise;
  fireEvent.click(screen.getByRole('button', { name: '刷新', exact: true }));
  await waitFor(() => expect(pageCalls()).toHaveLength(2));
  expectFrozen(); clickFrozenWrites(); expect(writes()).toHaveLength(0);
  await act(async () => { pending.resolve(readPage(LIST_QUERY + '0')); });
  await screen.findByText(first.title, { exact: true });
  expect(checkbox(first.id)).toHaveProperty('checked', false);
  expect(screen.getByRole('button', { name: SELECTED_READ })).toHaveProperty('disabled', true);
  expect(writes()).toHaveLength(0); expect(pageCalls()).toHaveLength(2);
});

it('keeps the page frozen after a manual mark succeeds until the new GET returns', async () => {
  const first = noteAt(0), pending = deferred<NotificationPage>();
  mount('/notifications?unread=true&tab=feed');
  await screen.findByText(first.title, { exact: true });
  fireEvent.click(checkbox(first.id));
  listReply = () => pending.promise;
  fireEvent.click(screen.getByRole('button', { name: SELECTED_READ }));
  await waitFor(() => expect(pageCalls()).toHaveLength(2));
  expect(writes()).toHaveLength(1);
  expect(writes()[0]?.[2]?.body).toEqual({ ids: [first.id] });
  expectFrozen(); clickFrozenWrites();
  expect(writes()).toHaveLength(1);
  await act(async () => { pending.resolve(readPage(LIST_QUERY + '0')); });
  await screen.findByText('合成通知 2', { exact: true });
  expect(screen.queryByText(first.title, { exact: true })).toBeNull();
  expect(screen.getByRole('button', { name: SELECTED_READ })).toHaveProperty('disabled', true);
  expect(writes()).toHaveLength(1);
});

it('does not recover an offset from a failed same-path refresh', async () => {
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText('合成通知 31', { exact: true });
  listReply = () => Promise.reject(new Error('Ordinary synthetic refresh unavailable'));
  fireEvent.click(screen.getByRole('button', { name: '刷新', exact: true }));
  await screen.findByRole('alert');
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(pageCalls()).toHaveLength(2);
  expectFrozen(); clickFrozenWrites(); expect(writes()).toHaveLength(0);
});

it('does not turn a failed initial GET into an empty successful page or automatic correction', async () => {
  listReply = () => Promise.reject(new Error('Ordinary synthetic list unavailable'));
  mount('/notifications?unread=true&offset=90&tab=feed');
  await screen.findByRole('alert');
  expect(locationParams()).toEqual({ unread: 'true', offset: '90', tab: 'feed' });
  expect(screen.queryByText('没有通知', { exact: true })).toBeNull();
  expect(pageCalls()).toHaveLength(1);
  expectFrozen(); clickFrozenWrites(); expect(writes()).toHaveLength(0);
});

it('ignores the old page GET after the person changes the unread filter', async () => {
  const pending = deferred<NotificationPage>();
  listReply = path => path === LIST_QUERY + '30' ? pending.promise : readPage(path);
  mount('/notifications?unread=true&offset=30&tab=feed');
  await waitFor(() => expect(pageCalls()).toHaveLength(1));
  fireEvent.click(screen.getByRole('checkbox', { name: '只看未读' }));
  await screen.findByText('合成通知 1', { exact: true });
  expect(locationParams()).toEqual({ tab: 'feed' });
  await act(async () => { pending.resolve({ items: [], total: 0, unread_count: 0 }); });
  expect(locationParams()).toEqual({ tab: 'feed' });
  expect(screen.getByText('合成通知 1', { exact: true })).toBeTruthy();
  expect(pageCalls().map(([, path]) => path)).toEqual([
    LIST_QUERY + '30', '/notifications?unread=false&limit=30&offset=0',
  ]);
  expect(writes()).toHaveLength(0);
});

it('does not carry a selection into a new page while that page is still loading', async () => {
  notes = makeNotes(61);
  const first = noteAt(0), pending = deferred<NotificationPage>();
  mount('/notifications?unread=true&tab=feed');
  await screen.findByText(first.title, { exact: true });
  fireEvent.click(checkbox(first.id));
  listReply = path => path === LIST_QUERY + '30' ? pending.promise : readPage(path);
  fireEvent.click(screen.getByTitle('2'));
  await waitFor(() => expect(pageCalls()).toHaveLength(2));
  expectFrozen(); clickFrozenWrites(); expect(writes()).toHaveLength(0);
  await act(async () => { pending.resolve(readPage(LIST_QUERY + '30')); });
  await screen.findByText('合成通知 31', { exact: true });
  expect(screen.getByRole('button', { name: SELECTED_READ })).toHaveProperty('disabled', true);
  expect(screen.queryByRole('checkbox', { name: '选择通知 ' + first.id })).toBeNull();
  expect(locationParams()).toEqual({ unread: 'true', tab: 'feed', offset: '30' });
  expect(writes()).toHaveLength(0);
});

it.each(['user', 'tenant'] as const)('does not apply the old refresh or selection after a normal %s change', async subject => {
  const previousLast = noteAt(30), pending = deferred<NotificationPage>();
  let held = false;
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText(previousLast.title, { exact: true });
  fireEvent.click(checkbox(previousLast.id));
  listReply = path => {
    if (!held) { held = true; return pending.promise; }
    return readPage(path);
  };
  fireEvent.click(screen.getByRole('button', { name: '刷新', exact: true }));
  await waitFor(() => expect(pageCalls()).toHaveLength(2));
  const original = member();
  me = subject === 'user' ? { ...original, user: { ...original.user, id: OTHER_USER } } :
    { ...original, tenant: { ...original.tenant, id: OTHER_TENANT } };
  notes = makeNotes(31, '新会话合成通知 ', 100);
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(screen.getByTestId('notification-user').textContent).toBe(me.tenant.id + ':' + me.user.id));
  await screen.findByText('新会话合成通知 31', { exact: true });
  expect(pageCalls()).toHaveLength(3);
  expect(screen.getByRole('button', { name: SELECTED_READ })).toHaveProperty('disabled', true);
  await act(async () => { pending.resolve({ items: [], total: 0, unread_count: 0 }); });
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(screen.getByText('新会话合成通知 31', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0); expect(pageCalls()).toHaveLength(3);
});

it('does not navigate or clear the new page when an old manual mark completes after a filter change', async () => {
  const pending = deferred<undefined>();
  notes = notes.map((note, index) => index === 30 ? { ...note, link: '/app/datasets/' + OBJECT } : note);
  const last = noteAt(30);
  writeReply = () => pending.promise;
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText(last.title, { exact: true });
  fireEvent.click(within(row(last.title)).getByRole('button', { name: '查看对象' }));
  await waitFor(() => expect(writes()).toHaveLength(1));
  fireEvent.click(screen.getByRole('checkbox', { name: '只看未读' }));
  await screen.findByText('合成通知 1', { exact: true });
  await act(async () => { pending.resolve(undefined); });
  expect(screen.getByTestId('notification-location').textContent).toBe('/notifications?tab=feed');
  expect(screen.queryByText('合成对象页', { exact: true })).toBeNull();
  expect(screen.getByText('合成通知 1', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(1);
  expect(writes()[0]?.[2]?.body).toEqual({ ids: [last.id] });
});

it('does not follow an old manual mark result into another identity', async () => {
  const pending = deferred<undefined>();
  notes = notes.map((note, index) => index === 0 ? { ...note, link: '/app/datasets/' + OBJECT } : note);
  const first = noteAt(0);
  writeReply = () => pending.promise;
  mount('/notifications?unread=true&tab=feed');
  await screen.findByText(first.title, { exact: true });
  fireEvent.click(within(row(first.title)).getByRole('button', { name: '查看对象' }));
  await waitFor(() => expect(writes()).toHaveLength(1));
  me = { ...member(), user: { ...member().user, id: OTHER_USER } };
  notes = makeNotes(1, '新会话合成通知 ', 200);
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await screen.findByText('新会话合成通知 1', { exact: true });
  expect(within(row('新会话合成通知 1')).getByRole('button', { name: '标为已读' })).toHaveProperty('disabled', false);
  await act(async () => { pending.resolve(undefined); });
  expect(screen.getByTestId('notification-location').textContent).toBe('/notifications?unread=true&tab=feed');
  expect(screen.queryByText('合成对象页', { exact: true })).toBeNull();
  expect(screen.getByText('新会话合成通知 1', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(1);
  expect(writes()[0]?.[2]?.body).toEqual({ ids: [first.id] });
});

it('recovers an all-notifications page from its filtered total rather than the unread count', async () => {
  notes = makeNotes(31).map(note => ({ ...note, read: true }));
  mount('/notifications?tab=feed&offset=90');
  await screen.findByText('合成通知 31', { exact: true });
  expect(locationParams()).toEqual({ tab: 'feed', offset: '30' });
  expect(pageCalls().map(([, path]) => path)).toEqual([
    '/notifications?unread=false&limit=30&offset=90',
    '/notifications?unread=false&limit=30&offset=30',
  ]);
  expect(screen.getByText('未读 0', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0);
});

it.each([
  ['negative', -1],
  ['fractional', 30.5],
] as const)('keeps a %s total unverified without navigating or marking anything read', async (_label, total) => {
  listReply = () => ({ items: [], total, unread_count: 1 });
  mount('/notifications?unread=true&offset=30&tab=feed');
  await screen.findByText('本页通知信息未能核对，请刷新后再试。', { exact: true });
  expectFrozen(); clickFrozenWrites();
  expect(locationParams()).toEqual({ unread: 'true', offset: '30', tab: 'feed' });
  expect(screen.getByRole('button', { name: '刷新', exact: true })).toHaveProperty('disabled', false);
  expect(pageCalls().map(([, path]) => path)).toEqual([LIST_QUERY + '30']);
  expect(writes()).toHaveLength(0);
});
