import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import type { RequestOptions } from '../../api/client';
import { Tasks } from './Tasks';
import { WORK_CHANGED } from './workModel';
import type { Job } from './workModel';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  network: vi.fn(),
  me: {
    tenant: { id: '00000000-0000-4000-8000-000000000010' },
    user: { id: '00000000-0000-4000-8000-000000000011' },
    features: [] as string[],
    timezone: 'UTC',
  },
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: fake.me }) }));

const userId = '00000000-0000-4000-8000-000000000011';
const otherUserId = '00000000-0000-4000-8000-000000000012';
const jobId = '00000000-0000-4000-8000-000000000201';
const otherJobId = '00000000-0000-4000-8000-000000000202';
const sourceId = '00000000-0000-4000-8000-000000000101';
const otherSourceId = '00000000-0000-4000-8000-000000000102';
const rejectedId = '00000000-0000-4000-8000-000000000901';
const readErrorId = '00000000-0000-4000-8000-000000000902';
const secondReadErrorId = '00000000-0000-4000-8000-000000000904';
const otherErrorId = '00000000-0000-4000-8000-000000000903';
const listPath = '/jobs?mine=true&limit=30&offset=0';
const jobPath = '/jobs/' + jobId;
const otherJobPath = '/jobs/' + otherJobId;
const cancelPath = jobPath + '/cancel';
const ended = '任务已结束，本次取消未受理';
const pending = '任务仍在排队，本次取消未受理';
const running = '任务仍在运行，本次取消未受理';
const outcomes = [ended, pending, running];
let hidden = false;

function job(status: Job['status'] = 'pending'): Job {
  const started = status === 'running' || status === 'done' || status === 'failed';
  const terminal = status === 'done' || status === 'failed' || status === 'canceled';
  return {
    id: jobId, kind: 'source_discovery', kind_label: '数据源发现',
    target: { type: 'source', id: sourceId }, status,
    attempts: started ? 1 : 0, max_attempts: 4,
    run_at: '2026-12-24T00:00:00Z',
    started_at: started ? '2026-12-24T00:00:01Z' : null,
    finished_at: terminal ? '2026-12-24T00:00:03Z' : null,
    progress: null, result: null,
    last_error: status === 'failed' ? '任务未成功完成，请查看有权限的目标对象或联系部署人员。'
      : status === 'canceled' ? '已取消（已执行的外部操作不会撤回）' : '',
    requested_by: userId, cancelable: status === 'pending',
    result_link: null, export_id: null,
  };
}
function otherJob(): Job {
  return {
    ...job('done'), id: otherJobId, target: { type: 'source', id: otherSourceId },
    result_link: null,
  };
}
function conflict(): ApiError {
  return new ApiError({
    status: 409, code: 'job_not_cancelable', message: '任务现在不可取消。',
    requestId: rejectedId,
  });
}
function readFailure(requestId: string): ApiError {
  return new ApiError({
    status: 500, code: 'internal_error', message: '合成读取暂未完成。',
    requestId,
  });
}
type Deferred<T> = {
  promise: Promise<T>; resolve: (value: T) => void; reject: (error: unknown) => void;
};
function deferred<T>(): Deferred<T> {
  let resolve: (value: T) => void = () => { throw new Error('Uninitialized fixture'); };
  let reject: (error: unknown) => void = () => { throw new Error('Uninitialized fixture'); };
  const promise = new Promise<T>((complete, fail) => { resolve = complete; reject = fail; });
  return { promise, resolve, reject };
}
type Scenario = {
  read: (index: number) => Promise<unknown>;
  cancel: () => Promise<unknown>;
  list?: () => Job[];
};
function install({ read, cancel, list = () => [job(), otherJob()] }: Scenario): void {
  fake.request.mockReset();
  let reads = 0;
  fake.request.mockImplementation((method, path) => {
    if (method === 'GET' && path === listPath) return Promise.resolve({ items: list(), total: 2 });
    if (method === 'GET' && path === jobPath) { reads += 1; return read(reads); }
    if (method === 'GET' && path === otherJobPath) return Promise.resolve(otherJob());
    if (method === 'POST' && path === cancelPath) return cancel();
    return Promise.reject(new Error('Unexpected synthetic request'));
  });
}
function tree(): ReactElement {
  return <ConfigProvider theme={{ token: { motion: false } }}><MemoryRouter initialEntries={['/tasks?job=' + jobId]}><Routes>
    <Route path="/tasks" element={<><Link to="/elsewhere">离开合成任务页</Link><Tasks /></>} />
    <Route path="/elsewhere" element={<p>已离开合成任务页</p>} />
  </Routes></MemoryRouter></ConfigProvider>;
}
async function advance(ms = 0): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}
async function visible(value: boolean): Promise<void> {
  await act(async () => {
    hidden = !value;
    document.dispatchEvent(new Event('visibilitychange'));
  });
}
async function settle<T>(work: Deferred<T>, value: T): Promise<void> {
  await act(async () => { work.resolve(value); });
  await advance();
}
async function reject(work: Deferred<unknown>, error: unknown): Promise<void> {
  await act(async () => { work.reject(error); });
  await advance();
}
async function show() {
  const view = render(tree());
  await advance();
  expect(detail().getByText(jobId, { exact: true })).toBeTruthy();
  return view;
}
function detail() {
  const drawer = within(screen.getByRole('dialog'));
  expect(drawer.getByText('任务详情', { exact: true })).toBeTruthy();
  return drawer;
}
async function click(button: HTMLElement): Promise<void> {
  await act(async () => { fireEvent.click(button); });
  await advance();
}
async function confirm(): Promise<HTMLButtonElement> {
  await click(detail().getByRole('button', { name: '取消任务' }));
  const button = screen.getByRole('button', { name: '确认取消' }) as HTMLButtonElement;
  await click(button);
  return button;
}
function calls(method: string, path: string): number {
  return fake.request.mock.calls.filter(([actualMethod, actualPath]) => actualMethod === method && actualPath === path).length;
}
function readSignal(index: number): AbortSignal | undefined {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === jobPath)[index - 1]?.[2]?.signal;
}
function noOutcome(): void {
  for (const text of outcomes) expect(screen.queryByText(text, { exact: true })).toBeNull();
}
function unverified(): void {
  const notice = within(detail().getByRole('region', { name: '取消结果说明' }));
  expect(notice.getByText('尚未核实当前任务状态，本次取消未受理', { exact: true })).toBeTruthy();
  noOutcome();
}
function noConflictNotice(): void {
  expect(screen.queryByRole('region', { name: '取消结果说明' })).toBeNull();
  noOutcome();
}
function originalRejection(): void {
  expect(detail().getByText('job_not_cancelable', { exact: true })).toBeTruthy();
  expect(detail().getByText(rejectedId, { exact: true })).toBeTruthy();
}
function noCancelAvailable(): void {
  const button = detail().queryByRole('button', { name: '取消任务' }) as HTMLButtonElement | null;
  expect(button === null || button.disabled).toBe(true);
}
async function selectOther(): Promise<void> {
  const row = screen.getByText('source:' + otherSourceId, { exact: true }).closest('tr');
  if (!row) throw new Error('Missing original synthetic task row');
  await click(within(row).getByRole('button', { name: '详情' }));
}
function onlyOriginalRequests(): void {
  expect(fake.request.mock.calls.every(([method, path]) =>
    method === 'GET' && [listPath, jobPath, otherJobPath].includes(path)
    || method === 'POST' && path === cancelPath)).toBe(true);
  expect(fake.network).not.toHaveBeenCalled();
}
beforeEach(() => {
  fake.me = {
    tenant: { id: '00000000-0000-4000-8000-000000000010' },
    user: { id: userId }, features: [], timezone: 'UTC',
  };
  hidden = false;
  fake.request.mockReset();
  fake.network.mockReset();
  fake.network.mockRejectedValue(new Error('No real network in this fixture'));
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-24T00:00:10Z'));
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  vi.stubGlobal('fetch', fake.network);
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  onlyOriginalRequests();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('the original explicitly rejected task cancellation and its later read', () => {
  it('explains each fresh terminal result without attributing it to the rejected cancellation', async () => {
    for (const status of ['done', 'failed', 'canceled'] as const) {
      const post = deferred<unknown>();
      const fresh = deferred<unknown>();
      install({
        read: (index) => index === 1 ? Promise.resolve(job()) : fresh.promise,
        cancel: () => post.promise,
      });
      const view = await show();
      expect(calls('POST', cancelPath)).toBe(0);
      const oldConfirm = await confirm();
      expect(calls('POST', cancelPath)).toBe(1);
      await reject(post, conflict());
      expect(calls('GET', jobPath)).toBe(2);
      originalRejection();
      unverified();
      noCancelAvailable();
      await click(oldConfirm);
      expect(calls('POST', cancelPath)).toBe(1);
      await settle(fresh, job(status));
      expect(detail().getByText(ended, { exact: true })).toBeTruthy();
      expect(detail().getAllByText({ done: '成功', failed: '失败', canceled: '已取消' }[status], { exact: true }).length).toBeGreaterThan(0);
      if (status === 'canceled') expect(detail().getByText('已取消（已执行的外部操作不会撤回）', { exact: true })).toBeTruthy();
      if (status === 'failed') expect(detail().getByText('任务未成功完成，请查看有权限的目标对象或联系部署人员。', { exact: true })).toBeTruthy();
      originalRejection();
      noCancelAvailable();
      expect(detail().queryByText('任务仍在运行，本次取消未受理', { exact: true })).toBeNull();
      await advance(6_000);
      expect(calls('GET', jobPath)).toBe(2);
      expect(calls('POST', cancelPath)).toBe(1);
      expect(calls('GET', listPath)).toBe(1);
      view.unmount();
      await advance();
    }
  });

  it('does not count a periodic terminal read completed before the conflict as the later refresh', async () => {
    const post = deferred<unknown>();
    const fresh = deferred<unknown>();
    install({
      read: (index) => index === 1 ? Promise.resolve(job()) : index === 2 ? Promise.resolve(job('done')) : fresh.promise,
      cancel: () => post.promise,
    });
    await show();
    await confirm();
    await advance(2_000);
    expect(calls('GET', jobPath)).toBe(2);
    expect(detail().getByText('成功', { exact: true })).toBeTruthy();
    noOutcome();
    await reject(post, conflict());
    expect(calls('GET', jobPath)).toBe(3);
    originalRejection();
    unverified();
    noCancelAvailable();
    await settle(fresh, job('done'));
    expect(detail().getByText(ended, { exact: true })).toBeTruthy();
    originalRejection();
    await advance(6_000);
    expect(calls('GET', jobPath)).toBe(3);
    expect(calls('POST', cancelPath)).toBe(1);
    expect(calls('GET', listPath)).toBe(1);
  });

  it('ignores the aborted pre-conflict read and follows a genuinely later running task to its terminal state', async () => {
    const post = deferred<unknown>();
    const prior = deferred<unknown>();
    const fresh = deferred<unknown>();
    install({
      read: (index) => index === 1 ? Promise.resolve(job()) : index === 2 ? prior.promise : index === 3 ? fresh.promise : Promise.resolve(job('done')),
      cancel: () => post.promise,
    });
    await show();
    await confirm();
    await advance(2_000);
    const priorSignal = readSignal(2);
    expect(priorSignal?.aborted).toBe(false);
    await reject(post, conflict());
    expect(priorSignal?.aborted).toBe(true);
    expect(calls('GET', jobPath)).toBe(3);
    await settle(prior, job('done'));
    originalRejection();
    unverified();
    await settle(fresh, job('running'));
    expect(detail().getByText(running, { exact: true })).toBeTruthy();
    expect(detail().queryByText(ended, { exact: true })).toBeNull();
    noCancelAvailable();
    await advance(1_999);
    expect(calls('GET', jobPath)).toBe(3);
    await advance(1);
    expect(detail().getByText(ended, { exact: true })).toBeTruthy();
    originalRejection();
    await advance(6_000);
    expect(calls('GET', jobPath)).toBe(4);
    expect(calls('POST', cancelPath)).toBe(1);
    expect(calls('GET', listPath)).toBe(1);
  });

  it('waits through hidden refreshes and clears an explanation on read failure until explicit recovery', async () => {
    const post = deferred<unknown>();
    install({
      read: (index) => index === 1 ? Promise.resolve(job())
        : index === 2 || index === 4 ? Promise.reject(readFailure(index === 2 ? readErrorId : secondReadErrorId))
        : Promise.resolve(job(index === 3 ? 'running' : 'done')),
      cancel: () => post.promise,
    });
    await show();
    await confirm();
    await visible(false);
    await reject(post, conflict());
    await advance(2_000);
    expect(calls('GET', jobPath)).toBe(1);
    originalRejection();
    unverified();
    noCancelAvailable();
    await visible(true);
    expect(calls('GET', jobPath)).toBe(2);
    originalRejection();
    expect(detail().getByText(readErrorId, { exact: true })).toBeTruthy();
    expect(detail().queryByRole('button', { name: '刷新真实状态' })).toBeNull();
    unverified();
    await click(detail().getByRole('button', { name: /^重\s*试$/ }));
    expect(calls('GET', jobPath)).toBe(3);
    expect(detail().getByText(running, { exact: true })).toBeTruthy();
    await advance(2_000);
    expect(calls('GET', jobPath)).toBe(4);
    originalRejection();
    expect(detail().getByText(secondReadErrorId, { exact: true })).toBeTruthy();
    expect(detail().queryByText(readErrorId, { exact: true })).toBeNull();
    expect(detail().queryByRole('button', { name: '刷新真实状态' })).toBeNull();
    unverified();
    noCancelAvailable();
    await click(detail().getByRole('button', { name: /^重\s*试$/ }));
    expect(calls('GET', jobPath)).toBe(5);
    expect(detail().getByText(ended, { exact: true })).toBeTruthy();
    originalRejection();
    await advance(2_000);
    expect(calls('GET', jobPath)).toBe(5);
    expect(calls('POST', cancelPath)).toBe(1);
    expect(calls('GET', listPath)).toBe(1);
  });

  it('does not infer a cancellation outcome from a wrong binding or malformed fresh result', async () => {
    // Deliberately malformed, wholly fictional DTOs are only defensive UI negatives.
    const malformed: unknown[] = [
      { ...job('done'), id: otherJobId },
      { ...job('done'), kind: 'file_ingest' },
      { ...job('done'), target: { type: 'dataset', id: sourceId } },
      { ...job('done'), target: { type: 'source', id: otherSourceId } },
      { ...job('done'), status: 'waiting' },
      { ...job('done'), cancelable: true },
      { ...job('done'), cancelable: 'false' },
    ];
    for (const value of malformed) {
      install({
        read: (index) => Promise.resolve(index === 1 ? job() : value),
        cancel: () => Promise.reject(conflict()),
      });
      const view = await show();
      const oldConfirm = await confirm();
      expect(calls('GET', jobPath)).toBe(2);
      originalRejection();
      unverified();
      noCancelAvailable();
      await click(oldConfirm);
      expect(calls('POST', cancelPath)).toBe(1);
      expect(calls('GET', listPath)).toBe(1);
      view.unmount();
      await advance();
    }
  });

  it('requires a new explicit confirmation after a verified fresh pending task is still cancelable', async () => {
    const first = deferred<unknown>();
    const fresh = deferred<unknown>();
    let posts = 0;
    let current = job();
    install({
      read: (index) => index === 1 ? Promise.resolve(job()) : index === 2 ? fresh.promise : Promise.resolve(current),
      cancel: () => {
        posts += 1;
        if (posts === 1) return first.promise;
        current = job('canceled');
        return Promise.resolve(current);
      },
      list: () => [current, otherJob()],
    });
    await show();
    const oldConfirm = await confirm();
    await reject(first, conflict());
    unverified();
    noCancelAvailable();
    await click(oldConfirm);
    expect(calls('POST', cancelPath)).toBe(1);
    await settle(fresh, job());
    expect(detail().getByText(pending, { exact: true })).toBeTruthy();
    originalRejection();
    expect((detail().getByRole('button', { name: '取消任务' }) as HTMLButtonElement).disabled).toBe(false);
    await click(oldConfirm);
    expect(calls('POST', cancelPath)).toBe(1);
    await advance(100);
    await confirm();
    expect(calls('POST', cancelPath)).toBe(2);
    expect(detail().getAllByText('已取消', { exact: true }).length).toBeGreaterThan(0);
    noConflictNotice();
    await advance(6_000);
    expect(calls('POST', cancelPath)).toBe(2);
    expect(calls('GET', jobPath)).toBe(3);
    expect(calls('GET', listPath)).toBe(2);
  });

  it('does not attach a late cancellation rejection to another job, identity or departed page', async () => {
    for (const scope of ['job', 'identity', 'leave']) {
      fake.me = { ...fake.me, user: { id: userId } };
      const post = deferred<unknown>();
      install({
        read: () => fake.me.user.id === userId ? Promise.resolve(job())
          : Promise.reject(new ApiError({ status: 404, code: 'job_not_found', message: '合成任务不可见', requestId: otherErrorId })),
        cancel: () => post.promise,
      });
      const view = await show();
      await confirm();
      if (scope === 'job') await selectOther();
      else if (scope === 'identity') {
        fake.me = { ...fake.me, user: { id: otherUserId } };
        view.rerender(tree());
        await advance();
      } else await click(screen.getByRole('link', { name: '离开合成任务页' }));
      await reject(post, conflict());
      noConflictNotice();
      expect(screen.queryByText(rejectedId, { exact: true })).toBeNull();
      expect(screen.queryByText('job_not_cancelable', { exact: true })).toBeNull();
      await advance(6_000);
      expect(calls('POST', cancelPath)).toBe(1);
      expect(calls('GET', jobPath)).toBe(scope === 'identity' ? 2 : 1);
      expect(calls('GET', otherJobPath)).toBe(scope === 'job' ? 1 : 0);
      if (scope === 'job') expect(detail().getByText(otherJobId, { exact: true })).toBeTruthy();
      if (scope === 'identity') expect(detail().getByText(otherErrorId, { exact: true })).toBeTruthy();
      if (scope === 'leave') expect(screen.getByText('已离开合成任务页', { exact: true })).toBeTruthy();
      view.unmount();
      await advance();
    }
  });

  it('aborts a conflict refresh and ignores its late terminal result after a scope change', async () => {
    for (const scope of ['job', 'identity', 'leave']) {
      fake.me = { ...fake.me, user: { id: userId } };
      const fresh = deferred<unknown>();
      install({
        read: (index) => fake.me.user.id !== userId
          ? Promise.reject(new ApiError({ status: 404, code: 'job_not_found', message: '合成任务不可见', requestId: otherErrorId }))
          : index === 1 ? Promise.resolve(job()) : fresh.promise,
        cancel: () => Promise.reject(conflict()),
      });
      const view = await show();
      await confirm();
      const signal = readSignal(2);
      expect(signal?.aborted).toBe(false);
      originalRejection();
      if (scope === 'job') await selectOther();
      else if (scope === 'identity') {
        fake.me = { ...fake.me, user: { id: otherUserId } };
        view.rerender(tree());
        await advance();
      } else await click(screen.getByRole('link', { name: '离开合成任务页' }));
      expect(signal?.aborted).toBe(true);
      await settle(fresh, job('done'));
      noConflictNotice();
      expect(screen.queryByText(rejectedId, { exact: true })).toBeNull();
      await advance(6_000);
      expect(calls('GET', jobPath)).toBe(scope === 'identity' ? 3 : 2);
      expect(calls('GET', otherJobPath)).toBe(scope === 'job' ? 1 : 0);
      expect(calls('POST', cancelPath)).toBe(1);
      if (scope === 'job') expect(detail().getByText(otherJobId, { exact: true })).toBeTruthy();
      if (scope === 'identity') expect(detail().getByText(otherErrorId, { exact: true })).toBeTruthy();
      if (scope === 'leave') expect(screen.getByText('已离开合成任务页', { exact: true })).toBeTruthy();
      view.unmount();
      await advance();
    }
  });

  it('keeps other errors generic even when the existing retry returns a terminal task', async () => {
    for (const [status, code] of [[409, 'version_conflict'], [500, 'internal_error'], [429, 'job_not_cancelable']] as const) {
      // The wrong-status pair is a defensive mock, not a claimed backend response.
      install({
        read: (index) => Promise.resolve(job(index === 1 ? 'pending' : 'done')),
        cancel: () => Promise.reject(new ApiError({ status, code, message: '合成普通错误', requestId: otherErrorId })),
      });
      const view = await show();
      await confirm();
      expect(detail().getByText(code, { exact: true })).toBeTruthy();
      expect(detail().getByText(otherErrorId, { exact: true })).toBeTruthy();
      expect(detail().getByText('成功', { exact: true })).toBeTruthy();
      noConflictNotice();
      await advance(2_000);
      expect(calls('POST', cancelPath)).toBe(1);
      expect(calls('GET', jobPath)).toBe(2);
      expect(calls('GET', listPath)).toBe(1);
      view.unmount();
      await advance();
    }
  });

  it('does not treat a local callback failure after a successful POST as a server cancellation refusal', async () => {
    let current = job();
    install({
      read: () => Promise.resolve(current),
      cancel: () => { current = job('canceled'); return Promise.resolve(current); },
      list: () => [current, otherJob()],
    });
    const dispatch = window.dispatchEvent.bind(window);
    // Deliberate local failure after the successful synthetic POST, not another HTTP reply.
    vi.spyOn(window, 'dispatchEvent').mockImplementation((event: Event) => {
      if (event.type === WORK_CHANGED) throw conflict();
      return dispatch(event);
    });
    await show();
    await confirm();
    expect(detail().getAllByText('已取消', { exact: true }).length).toBeGreaterThan(0);
    originalRejection();
    noConflictNotice();
    await advance(6_000);
    expect(calls('POST', cancelPath)).toBe(1);
    expect(calls('GET', jobPath)).toBe(3);
    expect(calls('GET', listPath)).toBe(2);
  });
});
