import { act, cleanup, render, renderHook, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import { Tasks } from './Tasks';
import { useTrackedJob } from './useTrackedJob';
import type { Job } from './workModel';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: { timezone: 'UTC', features: [], user: { id: 'fixture' } } }) }));

const id = '00000000-0000-4000-8000-000000000001';
const path = '/jobs/' + id;
const running: Job = {
  id, kind: 'ai_catalog', kind_label: '智能编目', target: { type: 'dataset', id: null },
  status: 'running', attempts: 1, max_attempts: 4, run_at: '2026-12-24T00:00:00Z',
  started_at: '2026-12-24T00:00:01Z', finished_at: null, progress: { done: 1, total: 4, unit: '行' },
  result: null, last_error: '', requested_by: null, cancelable: false, result_link: null, export_id: null,
};
let hidden = false;
beforeEach(() => {
  fake.request.mockReset();
  hidden = false;
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function advance(ms: number): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}
async function visible(value: boolean): Promise<void> {
  await act(async () => {
    hidden = !value;
    document.dispatchEvent(new Event('visibilitychange'));
  });
}
function detailCalls(): number {
  return fake.request.mock.calls.filter(([method, url]) => method === 'GET' && url === path).length;
}

it('tracks the opened job until its returned terminal status and progress are shown', async () => {
  const done: Job = { ...running, status: 'done', progress: { done: 4, total: 4, unit: '行' }, finished_at: '2026-12-24T00:00:03Z' };
  let response = running;
  fake.request.mockImplementation(async (method, url) => {
    if (method === 'GET' && url.startsWith('/jobs?')) return { items: [], total: 0 };
    if (method === 'GET' && url === path) return response;
    throw new Error('Unexpected fixture request');
  });
  render(<MemoryRouter initialEntries={['/tasks?job=' + id]}><Tasks /></MemoryRouter>);
  await advance(0);
  const detail = within(screen.getByRole('dialog'));
  expect(detail.getByText('1 / 4 行')).toBeTruthy();
  expect(detail.getByText('运行')).toBeTruthy();
  await advance(1_999);
  expect(detailCalls()).toBe(1);
  response = done;
  await advance(1);
  expect(detail.getByText('4 / 4 行')).toBeTruthy();
  expect(detail.getByText('成功')).toBeTruthy();
  await advance(6_000);
  expect(detailCalls()).toBe(2);
  expect(fake.request.mock.calls.every(([method]) => method === 'GET')).toBe(true);
});

it('pauses the open tracker while hidden and backs off at thirty seconds and five minutes', async () => {
  fake.request.mockResolvedValue(running);
  const hook = renderHook(() => useTrackedJob(id));
  await advance(0);
  expect(detailCalls()).toBe(1);
  await visible(false);
  await advance(30_000);
  expect(detailCalls()).toBe(1);
  await visible(true);
  expect(detailCalls()).toBe(2);
  await advance(4_999);
  expect(detailCalls()).toBe(2);
  await advance(1);
  expect(detailCalls()).toBe(3);
  await visible(false);
  await advance(265_000);
  expect(detailCalls()).toBe(3);
  await visible(true);
  expect(detailCalls()).toBe(4);
  await advance(14_999);
  expect(detailCalls()).toBe(4);
  await advance(1);
  expect(detailCalls()).toBe(5);
  hook.unmount();
  await visible(false);
  await visible(true);
  await advance(15_000);
  expect(detailCalls()).toBe(5);
});

it('allows only one pending read and releases the active request on hide or unmount', async () => {
  const release: ((value: Job) => void)[] = [];
  fake.request.mockImplementation(() => new Promise<Job>((resolve) => { release.push(resolve); }));
  const hook = renderHook(() => useTrackedJob(id));
  const first = fake.request.mock.calls[0]?.[2]?.signal;
  expect(first?.aborted).toBe(false);
  await advance(6_000);
  expect(detailCalls()).toBe(1);
  await visible(false);
  expect(first?.aborted).toBe(true);
  await visible(true);
  expect(detailCalls()).toBe(2);
  const second = fake.request.mock.calls[1]?.[2]?.signal;
  expect(second?.aborted).toBe(false);
  hook.unmount();
  expect(second?.aborted).toBe(true);
  await act(async () => { for (const finish of release) finish(running); });
  await advance(20_000);
  expect(detailCalls()).toBe(2);
});
