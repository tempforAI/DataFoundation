import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { Job } from '../tasks/workModel';
import { SourceDetail } from './SourceDetail';
import type { Source } from './types';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  network: vi.fn(),
  me: {
    tenant: { id: '00000000-0000-4000-8000-000000000010' },
    user: { id: '00000000-0000-4000-8000-000000000011' },
    features: ['df.source.manage'],
    timezone: 'UTC',
    deployment: { tier: 1, worker: true },
  },
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: fake.me }),
  useUnsaved: vi.fn(),
}));

const sourceId = '00000000-0000-4000-8000-000000000101';
const otherSourceId = '00000000-0000-4000-8000-000000000102';
const jobId = '00000000-0000-4000-8000-000000000201';
const otherJobId = '00000000-0000-4000-8000-000000000202';
const sourcePath = '/sources/' + sourceId;
const otherSourcePath = '/sources/' + otherSourceId;
const discoverPath = sourcePath + '/discover';
const jobPath = '/jobs/' + jobId;
const sourceName = '合成结构来源甲';
const otherSourceName = '合成结构来源乙';
const readerLabel = '已有发现任务';
const unavailable = '无法读取此来源已有发现任务。';

function source(id = sourceId, name = sourceName): Source {
  return {
    id, key: id === sourceId ? 'fixture_first' : 'fixture_second', name, type: 'postgresql',
    description: '普通合成来源状态',
    config: {
      host: 'inventory.example.invalid', port: 5432, database: 'fixture_catalog', username: 'fixture_reader',
      schemas: ['public'], sslmode: 'require', sslrootcert_pem: null, connect_timeout_seconds: 10,
      include_tables: [], exclude_tables: [],
    },
    config_redacted: false,
    credentials: { password: { set: true, updated_at: '2026-12-23T23:58:00Z', updated_by: fake.me.user.id } },
    allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'draft',
    connectivity: {
      status: 'ok', category: 'ok', checked_at: '2026-12-23T23:59:00Z',
      config_version_tested: 1, needs_retest: false,
    },
    discovery: { status: 'never', discovered_at: null, last_seq: null, truncated: false },
    config_version: 1, owner: { id: fake.me.user.id, name: '合成成员' },
    created_at: '2026-12-23T23:58:00Z', updated_at: '2026-12-23T23:59:00Z',
    network: { mode: 'direct' }, my_actions: ['discover', 'manage'],
  };
}
function job(overrides: Partial<Job> = {}): Job {
  return {
    id: jobId, kind: 'source_discovery', kind_label: '数据源发现',
    target: { type: 'source', id: sourceId }, status: 'running',
    attempts: 1, max_attempts: 4, run_at: '2026-12-24T00:00:00Z',
    started_at: '2026-12-24T00:00:01Z', finished_at: null,
    progress: { done: 1, total: 4, unit: 'objects' }, result: null, last_error: '',
    requested_by: fake.me.user.id, cancelable: false, result_link: '/app/sources/' + sourceId, export_id: null,
    ...overrides,
  };
}
function completed(): Job {
  return job({
    status: 'done', progress: { done: 4, total: 4, unit: 'objects' },
    finished_at: '2026-12-24T00:00:03Z',
  });
}
function conflict(details: unknown = { job_id: jobId }, status = 409, code = 'discovery_in_progress'): ApiError {
  return new ApiError({ status, code, message: '同来源已有发现任务', details });
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (error: unknown) => void } {
  let resolve: (value: T) => void = () => { throw new Error('Uninitialized fixture'); };
  let reject: (error: unknown) => void = () => { throw new Error('Uninitialized fixture'); };
  const promise = new Promise<T>((complete, fail) => { resolve = complete; reject = fail; });
  return { promise, resolve, reject };
}

type Scenario = {
  current?: Source | (() => Source);
  discover?: () => Promise<unknown>;
  readJob?: () => Promise<unknown>;
};
function install({ current = source(), discover = () => Promise.reject(conflict()),
  readJob = () => Promise.resolve(job()) }: Scenario = {}): void {
  fake.request.mockClear();
  fake.request.mockImplementation((method, path) => {
    if (method === 'GET' && path === sourcePath) return Promise.resolve(typeof current === 'function' ? current() : current);
    if (method === 'GET' && path === otherSourcePath) return Promise.resolve(source(otherSourceId, otherSourceName));
    if (method === 'POST' && path === discoverPath) return discover();
    if (method === 'GET' && path === jobPath) return readJob();
    return Promise.reject(new Error('Unexpected fixture request'));
  });
}
function tree(): ReactElement {
  return <MemoryRouter initialEntries={[sourcePath]}><Routes>
    <Route path="/sources/:id" element={<>
      <Link to={otherSourcePath}>切换合成来源</Link>
      <SourceDetail />
    </>} />
    <Route path="/sources" element={<p>已离开详情</p>} />
  </Routes></MemoryRouter>;
}
async function advance(ms = 0): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}
async function show() {
  const view = render(tree());
  await advance();
  expect(screen.getByRole('heading', { name: sourceName })).toBeTruthy();
  return view;
}
async function clickDiscovery(): Promise<HTMLButtonElement> {
  const button = screen.getByRole<HTMLButtonElement>('button', { name: '发现表结构' });
  expect(button.disabled).toBe(false);
  await act(async () => { fireEvent.click(button); });
  await advance();
  return button;
}
function calls(method: string, path: string): number {
  return fake.request.mock.calls.filter(([actualMethod, actualPath]) => actualMethod === method && actualPath === path).length;
}
function statusIs(text: string): void {
  const panel = within(screen.getByRole('region', { name: readerLabel }));
  const value = panel.getByText(text, { exact: true });
  expect(value.parentElement?.textContent).toBe('状态：' + text);
}
function noReturnedStatus(): void {
  const panel = screen.queryByRole('region', { name: readerLabel });
  if (panel !== null) {
    for (const text of ['排队', '运行', '成功', '失败', '已取消']) {
      expect(within(panel).queryByText(text, { exact: true })).toBeNull();
    }
  }
  expect(screen.queryByText('任务编号：' + jobId)).toBeNull();
}
function noProgress(): void {
  const panel = within(screen.getByRole('region', { name: readerLabel }));
  expect(panel.queryByText(/\d+(?:\.\d+)?\s*(?:%|\/)/)).toBeNull();
  expect(panel.queryByRole('progressbar')).toBeNull();
}
function noJobRead(): void {
  expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/jobs')).length).toBe(0);
}

beforeEach(() => {
  fake.request.mockReset();
  fake.network.mockReset();
  fake.network.mockImplementation(() => { throw new Error('No network in this display fixture'); });
  fake.me = {
    tenant: { id: '00000000-0000-4000-8000-000000000010' },
    user: { id: '00000000-0000-4000-8000-000000000011' },
    features: ['df.source.manage'], timezone: 'UTC', deployment: { tier: 1, worker: true },
  };
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-24T00:00:00Z'));
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.stubGlobal('fetch', fake.network);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  try {
    expect(fake.network).not.toHaveBeenCalled();
    expect(fake.request.mock.calls.every(([method, path]) =>
      method === 'GET' && [sourcePath, otherSourcePath, jobPath].includes(path)
      || method === 'POST' && path === discoverPath)).toBe(true);
    expect(calls('POST', discoverPath)).toBeLessThanOrEqual(1);
  } finally {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

describe('existing source discovery handoff', () => {
  it('tracks only the matching returned discovery through its terminal state', async () => {
    let returned = job({ status: 'pending', attempts: 0, cancelable: true, started_at: null, progress: null });
    install({ readJob: () => Promise.resolve(returned) });
    await show();
    await clickDiscovery();
    const panel = () => within(screen.getByRole('region', { name: readerLabel }));
    expect(panel().getByText('此来源已有发现任务')).toBeTruthy();
    expect(panel().getByText('任务编号：' + jobId)).toBeTruthy();
    statusIs('排队');
    expect(panel().queryAllByRole('button')).toHaveLength(0);
    expect(panel().queryAllByRole('link')).toHaveLength(0);
    expect(screen.queryByText('发现任务已提交')).toBeNull();
    expect(calls('POST', discoverPath)).toBe(1);
    expect(calls('GET', jobPath)).toBe(1);
    returned = job();
    await advance(1_999);
    expect(calls('GET', jobPath)).toBe(1);
    await advance(1);
    statusIs('运行');
    expect(panel().getByText('1 / 4 objects')).toBeTruthy();
    returned = job({
      status: 'done', progress: { done: 4, total: 4, unit: 'objects' },
      finished_at: '2026-12-24T00:00:03Z',
    });
    await advance(2_000);
    statusIs('成功');
    expect(panel().getByText('4 / 4 objects')).toBeTruthy();
    expect(calls('GET', jobPath)).toBe(3);
    await advance(8_000);
    expect(calls('GET', jobPath)).toBe(3);
    expect(calls('GET', sourcePath)).toBe(1);
    expect(fake.request.mock.calls.filter(([method]) => method === 'POST')).toHaveLength(1);
  });

  it('keeps the original already running discovery button disabled', async () => {
    const current = source();
    install({ current: { ...current, discovery: { ...current.discovery, status: 'running', last_seq: 1 } } });
    await show();
    const button = screen.getByRole<HTMLButtonElement>('button', { name: '发现表结构' });
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    await advance(6_000);
    expect(calls('POST', discoverPath)).toBe(0);
    noJobRead();
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
  });

  it('does not read jobs from absent or malformed conflict receipts', async () => {
    const receipts: unknown[] = [null, {}, { job_id: null }, { job_id: 7 },
      { job_id: 'not-a-job' }, { job_id: ' ' + jobId },
      { job_id: '00000000-0000-0000-0000-000000000000' },
      { job_id: 'ffffffff-ffff-ffff-ffff-ffffffffffff' }, { job_id: jobId, extra: true }];
    for (const details of receipts) {
      install({ discover: () => Promise.reject(conflict(details)) });
      const view = await show();
      await clickDiscovery();
      await advance(6_000);
      expect(calls('POST', discoverPath)).toBe(1);
      noJobRead();
      noReturnedStatus();
      expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
      view.unmount();
      await advance();
    }
  });

  it('does not reinterpret other response statuses or errors as this conflict', async () => {
    for (const error of [conflict({ job_id: jobId }, 503), conflict({ job_id: jobId }, 409, 'source_state_invalid'),
      new Error('Ordinary local fixture failure')]) {
      install({ discover: () => Promise.reject(error) });
      const view = await show();
      await clickDiscovery();
      await advance(6_000);
      expect(calls('POST', discoverPath)).toBe(1);
      noJobRead();
      noReturnedStatus();
      expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
      view.unmount();
      await advance();
    }
  });

  it('preserves the original accepted discovery receipt without tracking another job', async () => {
    let snapshot = source();
    install({ current: () => snapshot, discover: () => {
      snapshot = { ...snapshot, discovery: { ...snapshot.discovery, status: 'running', last_seq: 1 } };
      return Promise.resolve({ job_id: otherJobId, discovery_id: '00000000-0000-4000-8000-000000000301' });
    } });
    await show();
    await clickDiscovery();
    expect(screen.getByText('发现任务已提交')).toBeTruthy();
    expect(screen.getByText('任务编号：' + otherJobId)).toBeTruthy();
    expect(calls('GET', sourcePath)).toBe(2);
    expect(calls('POST', discoverPath)).toBe(1);
    noJobRead();
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
  });

  it('rejects a returned job for a different identifier kind or source', async () => {
    const wrongJobs = [
      job({ id: otherJobId }),
      job({ kind: 'export_run', kind_label: '查询导出' }),
      job({ target: { type: 'dataset', id: sourceId } }),
      job({ target: { type: 'source', id: otherSourceId } }),
      job({ target: { type: 'source', id: null } }),
      { ...job(), status: 'unknown' },
    ];
    for (const value of wrongJobs) {
      install({ readJob: () => Promise.resolve({
        ...value, progress: { done: 71, total: 99, unit: 'objects' },
        last_error: '本例不相符任务的说明', result_link: '/app/tasks?job=' + otherJobId,
      }) });
      const view = await show();
      await clickDiscovery();
      expect(screen.getByText(unavailable)).toBeTruthy();
      noReturnedStatus();
      expect(screen.queryByText('71 / 99 objects')).toBeNull();
      expect(screen.queryByText('本例不相符任务的说明')).toBeNull();
      await advance(8_000);
      expect(calls('GET', jobPath)).toBe(1);
      expect(calls('POST', discoverPath)).toBe(1);
      view.unmount();
      await advance();
    }
  });

  it('does not invent progress when the requested job cannot be read', async () => {
    install({ readJob: () => Promise.reject(new ApiError({
      status: 404, code: 'job_not_found', message: '本例任务不可读取',
    })) });
    await show();
    await clickDiscovery();
    expect(screen.getByText(unavailable)).toBeTruthy();
    noReturnedStatus();
    await advance(8_000);
    expect(calls('GET', jobPath)).toBe(1);
    expect(calls('GET', sourcePath)).toBe(1);
    expect(calls('POST', discoverPath)).toBe(1);
    expect(screen.queryByRole('button', { name: '取消任务' })).toBeNull();
  });

  it('waits for a matching response before displaying a job status', async () => {
    const pending = deferred<Job>();
    install({ readJob: () => pending.promise });
    await show();
    await clickDiscovery();
    expect(screen.getByText('正在读取此来源已有发现任务')).toBeTruthy();
    noReturnedStatus();
    await advance(6_000);
    expect(calls('GET', jobPath)).toBe(1);
    await act(async () => { pending.resolve({ ...completed(), progress: null }); });
    await advance();
    statusIs('成功');
    noProgress();
    expect(calls('GET', jobPath)).toBe(1);
  });

  it('aborts the tracker on a route change and ignores its late response', async () => {
    for (const destination of ['切换合成来源', '数据源']) {
      const pending = deferred<Job>();
      install({ readJob: () => pending.promise });
      const view = await show();
      await clickDiscovery();
      const signal = fake.request.mock.calls.find(([method, path]) => method === 'GET' && path === jobPath)?.[2]?.signal;
      expect(signal?.aborted).toBe(false);
      await act(async () => { fireEvent.click(screen.getByRole('link', { name: destination })); });
      await advance();
      if (destination === '切换合成来源') expect(screen.getByRole('heading', { name: otherSourceName })).toBeTruthy();
      else expect(screen.getByText('已离开详情')).toBeTruthy();
      expect(signal?.aborted).toBe(true);
      await act(async () => { pending.resolve(completed()); });
      await advance(8_000);
      expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
      noReturnedStatus();
      expect(calls('GET', jobPath)).toBe(1);
      expect(calls('GET', otherSourcePath)).toBe(destination === '切换合成来源' ? 1 : 0);
      expect(calls('POST', discoverPath)).toBe(1);
      view.unmount();
      await advance();
    }
  });

  it('aborts the tracker when the current session identity changes', async () => {
    const pending = deferred<Job>();
    install({ readJob: () => pending.promise });
    const view = await show();
    await clickDiscovery();
    const signal = fake.request.mock.calls.find(([method, path]) => method === 'GET' && path === jobPath)?.[2]?.signal;
    expect(signal?.aborted).toBe(false);
    const lateJob = completed();
    fake.me = { ...fake.me, user: { id: '00000000-0000-4000-8000-000000000012' } };
    view.rerender(tree());
    await advance();
    expect(signal?.aborted).toBe(true);
    await act(async () => { pending.resolve(lateJob); });
    await advance(8_000);
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
    noReturnedStatus();
    expect(calls('GET', jobPath)).toBe(1);
    expect(calls('GET', sourcePath)).toBe(2);
    expect(calls('POST', discoverPath)).toBe(1);
  });

  it('does not attach a late discovery conflict to another source page', async () => {
    const response = deferred<unknown>();
    install({ discover: () => response.promise });
    await show();
    await clickDiscovery();
    await act(async () => { fireEvent.click(screen.getByRole('link', { name: '切换合成来源' })); });
    await advance();
    expect(screen.getByRole('heading', { name: otherSourceName })).toBeTruthy();
    await act(async () => { response.reject(conflict()); });
    await advance(8_000);
    noJobRead();
    noReturnedStatus();
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
    expect(calls('POST', discoverPath)).toBe(1);
  });

  it('does not submit twice while the original discovery request is pending', async () => {
    const response = deferred<unknown>();
    const pending = deferred<Job>();
    install({ discover: () => response.promise, readJob: () => pending.promise });
    await show();
    const button = await clickDiscovery();
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    await advance();
    expect(calls('POST', discoverPath)).toBe(1);
    await act(async () => { response.reject(conflict()); });
    await advance(6_000);
    expect(calls('POST', discoverPath)).toBe(1);
    expect(calls('GET', jobPath)).toBe(1);
    await act(async () => { pending.resolve(completed()); });
    await advance(6_000);
    expect(calls('POST', discoverPath)).toBe(1);
  });

  it('does not track a receipt without its current identity and source scope', async () => {
    for (const scope of ['user', 'tenant', 'source']) {
      install({ current: scope === 'source' ? { ...source(), id: otherSourceId } : source() });
      if (scope === 'user') fake.me = { ...fake.me, user: { id: '' } };
      if (scope === 'tenant') fake.me = { ...fake.me, tenant: { id: '' } };
      const view = await show();
      await clickDiscovery();
      await advance(6_000);
      expect(calls('POST', discoverPath)).toBe(1);
      noJobRead();
      noReturnedStatus();
      expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
      view.unmount();
      await advance();
      fake.me = {
        ...fake.me,
        tenant: { id: '00000000-0000-4000-8000-000000000010' },
        user: { id: '00000000-0000-4000-8000-000000000011' },
      };
    }
    install({ readJob: () => Promise.resolve(job({ progress: null })) });
    const view = await show();
    await clickDiscovery();
    statusIs('运行');
    noProgress();
    fake.me = { ...fake.me, features: [] };
    view.rerender(tree());
    await advance(6_000);
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
    expect(screen.queryByRole('button', { name: '发现表结构' })).toBeNull();
    expect(calls('GET', jobPath)).toBe(1);
    fake.me = { ...fake.me, features: ['df.source.manage'] };
    view.rerender(tree());
    await advance(6_000);
    expect(screen.getByRole('button', { name: '发现表结构' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
    noReturnedStatus();
    expect(calls('GET', jobPath)).toBe(1);
    expect(calls('GET', sourcePath)).toBe(1);
    expect(calls('POST', discoverPath)).toBe(1);
    view.unmount();
    await advance();

    const response = deferred<unknown>();
    install({ discover: () => response.promise });
    const pendingView = await show();
    await clickDiscovery();
    fake.me = { ...fake.me, features: [] };
    pendingView.rerender(tree());
    await advance();
    fake.me = { ...fake.me, features: ['df.source.manage'] };
    pendingView.rerender(tree());
    await advance();
    await act(async () => { response.reject(conflict()); });
    await advance(8_000);
    noJobRead();
    noReturnedStatus();
    expect(screen.queryByRole('region', { name: readerLabel })).toBeNull();
    expect(screen.queryByText('discovery_in_progress')).toBeNull();
    expect(calls('GET', sourcePath)).toBe(1);
    expect(calls('POST', discoverPath)).toBe(1);
  });
});
