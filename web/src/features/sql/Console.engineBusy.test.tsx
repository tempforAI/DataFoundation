import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import type { Me } from '../../app/session';
import { Console } from './Console';
import type { QueryResponse } from './model';
import { SqlWorkspaceProvider } from './workspace';

type QueryInput = components['schemas']['QueryInput'];
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  network: vi.fn<() => Promise<never>>(),
  takeDraft: vi.fn<() => string | null>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me }),
  useUnsaved: () => undefined,
}));
vi.mock('../../shared/draftStore', () => ({ takeDraft: fake.takeDraft }));

const TENANT = '00000000-0000-4000-8000-000000000c01';
const USER = '00000000-0000-4000-8000-000000000c02';
const OTHER_USER = '00000000-0000-4000-8000-000000000c03';
const REQUEST_ID = '00000000-0000-4000-8000-000000000c04';
const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const WAIT = /^操作太频繁,请 \d+ 秒后再试$/;
const PERMISSIONS = '/me/permissions?limit=50&offset=0&q=';
const HISTORY = '/queries/history?limit=100';

function member(user = USER): Me {
  return {
    user: { id: user, name: user === USER ? '合成查询读者' : '另一合成查询读者', email: 'busy-reader@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '合成机构' },
    features: ['df.sql.use'],
    deployment: { mode: 'single', tier: 1, worker: true, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function busyError(seconds: number | null = 2): ApiError {
  return new ApiError({
    status: 429, code: 'engine_busy', message: '合成引擎繁忙',
    requestId: REQUEST_ID, retryAfterSeconds: seconds,
  });
}
function response(queryId: string): QueryResponse {
  return {
    query_id: queryId, columns: [{ name: '1', type: 'INTEGER', masked: false }], rows: [[1]],
    row_count: 1, truncated: false, truncated_by: null, elapsed_ms: 1,
    applied: { filtered: false, summary: '合成常量回包', datasets: [] },
  };
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((finish, fail) => { resolve = finish; reject = fail; });
  return { promise, resolve, reject };
}
type Delayed = ReturnType<typeof deferred<QueryResponse>>;
type QueryPlan = Error | Delayed | 'ok';
let me: Me;
let plans: QueryPlan[];
let unexpected: string[];
let historyFailure: ApiError | null;
let cancelFailure: ApiError | null;

function queryCalls(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method, path]) => method === 'POST' && path === '/queries');
}
function queryId(index: number): string {
  const id = (queryCalls()[index]?.[2]?.body as { query_id?: unknown } | undefined)?.query_id;
  if (typeof id !== 'string' || !UUID4.test(id)) throw new Error('Expected an original UUIDv4 query correlation ID');
  return id;
}
function signal(index: number): AbortSignal {
  const value = queryCalls()[index]?.[2]?.signal;
  if (!value) throw new Error('Expected the original Console request signal');
  return value;
}
function runButton(): HTMLButtonElement {
  const node = screen.getByRole('button', { name: /^(?:loading )?运\s*行$/ });
  if (!(node instanceof HTMLButtonElement)) throw new Error('Expected the existing run button');
  return node;
}
function editor(): HTMLTextAreaElement {
  const node = screen.getByRole('textbox', { name: 'SQL' });
  if (!(node instanceof HTMLTextAreaElement)) throw new Error('Expected the existing SQL editor');
  return node;
}
function waitMessage(seconds: number): void {
  expect(screen.getByText('操作太频繁,请 ' + String(seconds) + ' 秒后再试', { exact: true })).toBeTruthy();
  expect(runButton().disabled).toBe(true);
}
function noWait(): void {
  expect(screen.queryByText(WAIT)).toBeNull();
}
async function advance(ms: number): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}
async function clickRun(): Promise<void> {
  await act(async () => { fireEvent.click(runButton()); });
  await advance(0);
}
async function shortcuts(): Promise<void> {
  await act(async () => {
    fireEvent.keyDown(editor(), { key: 'Enter', code: 'Enter', ctrlKey: true });
    fireEvent.keyDown(editor(), { key: 'Enter', code: 'Enter', metaKey: true });
  });
  await advance(0);
}
function setSql(value = 'SELECT 1'): void {
  fireEvent.change(editor(), { target: { value } });
}
function Fixture(): ReactElement {
  return <MemoryRouter initialEntries={['/sql']}>
    <Link to="/away">离开合成控制台</Link>
    <Link to="/sql">回到合成控制台</Link>
    <SqlWorkspaceProvider>
      <Routes>
        <Route path="/sql" element={<Console />} />
        <Route path="/away" element={<p>合成其它页面</p>} />
      </Routes>
    </SqlWorkspaceProvider>
  </MemoryRouter>;
}

beforeEach(() => {
  me = member(); plans = []; unexpected = []; historyFailure = null; cancelFailure = null;
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-24T00:01:00Z'));
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  // Workspace remains real; no saved text is read or written by this fixture.
  fake.takeDraft.mockReset().mockReturnValue(null);
  fake.network.mockReset().mockRejectedValue(new Error('No external requests are part of this synthetic Console fixture'));
  vi.stubGlobal('fetch', fake.network);
  fake.request.mockReset().mockImplementation(async (method, path, options) => {
    if (method === 'GET' && path === PERMISSIONS) {
      return { features: [], attributes: [], datasets: { items: [], total: 0 } };
    }
    if (method === 'GET' && path === HISTORY) {
      if (historyFailure !== null) {
        const observed = historyFailure;
        historyFailure = null;
        throw observed;
      }
      return { items: [], total: 0 };
    }
    if (method === 'POST' && path === '/queries') {
      const body = options?.body as QueryInput | undefined;
      if (typeof body?.sql !== 'string' || body.sql.trim() !== 'SELECT 1'
        || body.context !== 'console' || typeof body.query_id !== 'string' || !UUID4.test(body.query_id)) {
        unexpected.push(method + ' ' + path + ' outside the fixed ordinary mock body');
        throw new Error('Only the fixed, never-executed SELECT 1 body is part of this fixture');
      }
      const next = plans.shift();
      if (next instanceof Error) throw next;
      if (next === 'ok') return response(body.query_id);
      if (next !== undefined) return await next.promise;
    }
    if (method === 'POST' && /^\/queries\/[0-9a-f-]{36}\/cancel$/i.test(path) && cancelFailure) {
      expect(path).toBe('/queries/' + queryId(0) + '/cancel');
      throw cancelFailure;
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Request outside the fixed existing Console mocks');
  });
});
afterEach(() => {
  cleanup();
  try {
    expect(unexpected).toEqual([]);
    expect(fake.network).not.toHaveBeenCalled();
    expect(fake.request.mock.calls.every(([method, path]) =>
      (method === 'GET' && (path === PERMISSIONS || path === HISTORY))
      || (method === 'POST' && (path === '/queries' || /^\/queries\/[0-9a-f-]{36}\/cancel$/i.test(path))),
    )).toBe(true);
  } finally {
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it('honors the actual two-second busy response for both manual entries without ever resubmitting automatically', async () => {
  plans = [busyError(), 'ok'];
  render(<Fixture />); await advance(0);
  setSql(); await clickRun();
  expect(queryCalls()).toHaveLength(1);
  const first = queryId(0);
  expect(signal(0).aborted).toBe(false);
  waitMessage(2);
  expect(screen.getByText('engine_busy', { exact: true })).toBeTruthy();
  expect(screen.getByText(REQUEST_ID, { exact: true })).toBeTruthy();
  expect(screen.getByRole('button', { name: '复制请求编号' })).toBeTruthy();
  await clickRun(); await shortcuts();
  expect(queryCalls()).toHaveLength(1);
  await advance(999); waitMessage(2);
  await advance(1); waitMessage(1);
  await clickRun(); await shortcuts();
  expect(queryCalls()).toHaveLength(1);
  await advance(999); waitMessage(1);
  await advance(1); noWait();
  expect(runButton().disabled).toBe(false);
  expect(queryCalls()).toHaveLength(1);
  await advance(5_000);
  expect(queryCalls()).toHaveLength(1);
  await clickRun();
  expect(queryCalls()).toHaveLength(2);
  expect(queryId(1)).not.toBe(first);
  expect(screen.getByText('合成常量回包', { exact: true })).toBeTruthy();
  expect(screen.getByText('查询编号：' + queryId(1), { exact: true })).toBeTruthy();
  expect(queryCalls().map((call) => call[2]?.body)).toEqual([
    { sql: 'SELECT 1', context: 'console', query_id: first },
    { sql: 'SELECT 1', context: 'console', query_id: queryId(1) },
  ]);
});

it('keeps one mounted Console deadline across editing and ordinary tab changes rather than bypassing it', async () => {
  plans = [busyError()];
  render(<Fixture />); await advance(0);
  setSql(); await clickRun(); waitMessage(2);
  await advance(400);
  setSql('  SELECT 1  ');
  fireEvent.click(screen.getByRole('button', { name: 'Add tab' }));
  await advance(0);
  expect(screen.getAllByRole('tab', { name: /^查询 \d+$/ })).toHaveLength(2);
  expect(editor().value).toBe('');
  setSql(); waitMessage(2);
  await clickRun(); await shortcuts();
  expect(queryCalls()).toHaveLength(1);
  fireEvent.click(screen.getByRole('tab', { name: '查询 1' }));
  await advance(0);
  expect(editor().value).toBe('  SELECT 1  ');
  await advance(600); waitMessage(1);
  await advance(1_000); noWait();
  expect(runButton().disabled).toBe(false);
  expect(queryCalls()).toHaveLength(1);
});

it('measures elapsed monotonic time even when the wall clock jumps forwards and backwards', async () => {
  plans = [busyError()];
  render(<Fixture />); await advance(0);
  setSql(); await clickRun(); waitMessage(2);
  await advance(400);
  const elapsed = performance.now();
  vi.setSystemTime(new Date('2036-12-24T00:00:00Z'));
  expect(performance.now()).toBe(elapsed);
  await advance(0); waitMessage(2);
  await advance(600); waitMessage(1);
  const second = performance.now();
  vi.setSystemTime(new Date('2020-01-01T00:00:00Z'));
  expect(performance.now()).toBe(second);
  await advance(0); waitMessage(1);
  await advance(1_000); noWait();
  expect(runButton().disabled).toBe(false);
  expect(queryCalls()).toHaveLength(1);
});

it('does not invent a busy delay for another error or missing nonpositive fractional or unsafe parsed seconds', async () => {
  // These are defensive already-parsed error DTOs, not claims about raw HTTP header spelling.
  const invalid: Error[] = [
    new ApiError({ status: 503, code: 'engine_busy', message: '合成服务错误', retryAfterSeconds: 2 }),
    new ApiError({ status: 429, code: 'too_many_requests', message: '合成其它限流', retryAfterSeconds: 2 }),
    busyError(null),
    new ApiError({ status: 429, code: 'engine_busy', message: '合成缺少等待值' }),
    ...[0, -1, 0.5, 1.5, Number.POSITIVE_INFINITY, Number.NaN, Number.MAX_SAFE_INTEGER + 1].map((value) => busyError(value)),
    new Error('Synthetic local failure'),
  ];
  plans = [...invalid];
  render(<Fixture />); await advance(0); setSql();
  for (const [index] of invalid.entries()) {
    await clickRun();
    expect(queryCalls()).toHaveLength(index + 1);
    noWait();
    expect(runButton().disabled).toBe(false);
  }
  await advance(5_000);
  noWait();
  expect(queryCalls()).toHaveLength(invalid.length);
  expect(new Set(queryCalls().map((_call, index) => queryId(index))).size).toBe(invalid.length);
});

it('ignores an aborted original query busy error after the existing explicit stop-waiting action', async () => {
  const delayed = deferred<QueryResponse>();
  plans = [delayed, 'ok'];
  render(<Fixture />); await advance(0); setSql(); await clickRun();
  const current = signal(0);
  expect(current.aborted).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: '仅停止本地等待' }));
  await advance(0);
  expect(current.aborted).toBe(true);
  expect(screen.getByText('已停止等待此请求。服务器尚未确认取消；查询可能继续运行。', { exact: true })).toBeTruthy();
  await act(async () => { delayed.reject(busyError()); });
  await advance(0); noWait();
  expect(runButton().disabled).toBe(false);
  expect(screen.queryByText('engine_busy', { exact: true })).toBeNull();
  expect(fake.request.mock.calls.filter(([, path]) => path.endsWith('/cancel'))).toHaveLength(0);
  expect(queryCalls()).toHaveLength(1);
  await clickRun();
  expect(queryCalls()).toHaveLength(2);
  expect(queryId(1)).not.toBe(queryId(0));
});

it('does not turn a synthetic original cancel or history error into a query submission cooldown', async () => {
  const delayed = deferred<QueryResponse>();
  // Defensive same-shaped DTOs on other operations, not a claim that the cancel or history API emits engine_busy.
  plans = [delayed]; cancelFailure = busyError();
  render(<Fixture />); await advance(0); setSql(); await clickRun();
  const original = signal(0);
  fireEvent.click(screen.getByRole('button', { name: '取消查询' }));
  await advance(0);
  expect(fake.request.mock.calls.filter(([, path]) => path.endsWith('/cancel'))).toHaveLength(1);
  expect(original.aborted).toBe(false);
  expect(screen.getByText('服务器未确认取消。查询可能继续运行，可选择停止本地等待。', { exact: true })).toBeTruthy();
  noWait();
  await act(async () => { delayed.resolve(response(queryId(0))); });
  await advance(0);
  expect(runButton().disabled).toBe(false);
  const historyCount = fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === HISTORY).length;
  historyFailure = busyError();
  fireEvent.click(screen.getByRole('button', { name: /^历\s*史$/ }));
  await advance(0);
  expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === HISTORY)).toHaveLength(historyCount + 1);
  expect(historyFailure).toBeNull();
  expect(screen.getByText('我的最近查询', { exact: true })).toBeTruthy();
  noWait();
  expect(runButton().disabled).toBe(false);
  expect(queryCalls()).toHaveLength(1);
  await advance(3_000);
  expect(queryCalls()).toHaveLength(1);
});

it('discards a late busy rejection after leaving and does not retain a finished Console countdown on return', async () => {
  const delayed = deferred<QueryResponse>();
  plans = [delayed, busyError()];
  render(<Fixture />); await advance(0); setSql(); await clickRun();
  const original = signal(0);
  fireEvent.click(screen.getByRole('link', { name: '离开合成控制台' }));
  await advance(0);
  expect(original.aborted).toBe(true);
  expect(screen.queryByRole('textbox', { name: 'SQL' })).toBeNull();
  await act(async () => { delayed.reject(busyError()); });
  await advance(0); noWait();
  fireEvent.click(screen.getByRole('link', { name: '回到合成控制台' }));
  await advance(0);
  expect(editor().value).toBe('SELECT 1');
  noWait(); expect(runButton().disabled).toBe(false);
  await clickRun(); waitMessage(2);
  fireEvent.click(screen.getByRole('link', { name: '离开合成控制台' }));
  await advance(250);
  noWait(); expect(queryCalls()).toHaveLength(2);
  fireEvent.click(screen.getByRole('link', { name: '回到合成控制台' }));
  await advance(0);
  noWait(); expect(runButton().disabled).toBe(false);
  expect(queryCalls()).toHaveLength(2);
  await advance(3_000);
  noWait(); expect(runButton().disabled).toBe(false);
  expect(queryCalls()).toHaveLength(2);
});

it('uses the real identity-scoped workspace remount so old pending errors and waiting state do not reach another identity', async () => {
  const delayed = deferred<QueryResponse>();
  plans = [delayed, busyError()];
  const view = render(<Fixture />); await advance(0); setSql(); await clickRun();
  const original = signal(0);
  me = member(OTHER_USER); view.rerender(<Fixture />);
  await advance(0);
  expect(original.aborted).toBe(true);
  expect(editor().value).toBe('');
  await act(async () => { delayed.reject(busyError()); });
  await advance(0); noWait();
  expect(screen.queryByText(REQUEST_ID, { exact: true })).toBeNull();
  setSql(); await clickRun(); waitMessage(2);
  me = member(); view.rerender(<Fixture />);
  await advance(0);
  expect(editor().value).toBe('');
  noWait();
  setSql();
  expect(runButton().disabled).toBe(false);
  await advance(3_000);
  noWait(); expect(queryCalls()).toHaveLength(2);
});
