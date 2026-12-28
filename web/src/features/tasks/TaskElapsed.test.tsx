import { act, cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import { ElapsedJob } from './ElapsedJob';
import { Tasks } from './Tasks';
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
const running: Job = {
  id, kind: 'ai_catalog', kind_label: '智能编目', target: { type: 'dataset', id: null },
  status: 'running', attempts: 1, max_attempts: 4, run_at: '2026-12-24T00:00:00Z',
  started_at: '2026-12-24T00:00:00Z', finished_at: null, progress: null,
  result: null, last_error: '', requested_by: null, cancelable: false, result_link: null, export_id: null,
};
let hidden = false;
beforeEach(() => {
  fake.request.mockReset();
  hidden = false;
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-24T00:00:59Z'));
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

it('shows real elapsed running time and switches to the returned progress or terminal status', async () => {
  let response = running;
  fake.request.mockImplementation(async (method, path) => {
    if (method === 'GET' && path.startsWith('/jobs?')) return { items: [], total: 0 };
    if (method === 'GET' && path === '/jobs/' + id) return response;
    throw new Error('Unexpected fixture request');
  });
  render(<MemoryRouter initialEntries={['/tasks?job=' + id]}><Tasks /></MemoryRouter>);
  await advance(0);
  const detail = within(screen.getByRole('dialog'));
  expect(detail.getByText('运行中 · 已用 00:59')).toBeTruthy();
  expect(detail.queryByRole('progressbar')).toBeNull();
  await advance(1_000);
  expect(detail.getByText('运行中 · 已用 01:00')).toBeTruthy();
  response = { ...running, progress: { done: 1, total: 4, unit: '行' } };
  await advance(1_000);
  expect(detail.getByText('1 / 4 行')).toBeTruthy();
  expect(detail.queryByText(/运行中 · 已用/)).toBeNull();
  response = { ...running, status: 'done', finished_at: '2026-12-24T00:01:03Z' };
  await advance(2_000);
  expect(detail.getByText('成功')).toBeTruthy();
  expect(detail.queryByText(/运行中 · 已用/)).toBeNull();
  expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/jobs/' + id)).toHaveLength(3);
  expect(fake.request.mock.calls.every(([method]) => method === 'GET')).toBe(true);
});

it('pauses only the elapsed timer while hidden and releases it on unmount', async () => {
  const view = render(<ElapsedJob startedAt="2026-12-24T08:00:00+08:00" />);
  expect(screen.getByText('运行中 · 已用 00:59')).toBeTruthy();
  expect(vi.getTimerCount()).toBe(1);
  await advance(1_000);
  expect(screen.getByText('运行中 · 已用 01:00')).toBeTruthy();
  await visible(false);
  expect(vi.getTimerCount()).toBe(0);
  await advance(3_000);
  expect(screen.getByText('运行中 · 已用 01:00')).toBeTruthy();
  await visible(true);
  expect(screen.getByText('运行中 · 已用 01:03')).toBeTruthy();
  expect(vi.getTimerCount()).toBe(1);
  view.unmount();
  await visible(false);
  await visible(true);
  expect(vi.getTimerCount()).toBe(0);
  expect(fake.request).not.toHaveBeenCalled();
});

it('does not invent an elapsed duration before an available real start time', () => {
  const missing = render(<ElapsedJob startedAt={null} />);
  expect(screen.getByText('运行中')).toBeTruthy();
  expect(screen.queryByText(/已用/)).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
  missing.unmount();
  const future = render(<ElapsedJob startedAt="2026-12-24T00:01:01Z" />);
  expect(screen.getByText('运行中')).toBeTruthy();
  expect(screen.queryByText(/已用/)).toBeNull();
  future.unmount();
  expect(vi.getTimerCount()).toBe(0);
});
