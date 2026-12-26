import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type * as ClientModule from '../../api/client';
import type { QueryResponse } from './model';
import { Console } from './Console';

const fake = vi.hoisted(() => ({ request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>() }));
vi.mock('../../api/client', async () => ({
  ...(await vi.importActual<typeof ClientModule>('../../api/client')),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: { tenant: { id: 'synthetic-tenant' }, user: { id: 'synthetic-user' }, timezone: 'UTC',
    features: ['df.sql.use'], deployment: { worker: true },
    limits: { sql: { max_rows: 10_000, timeout_seconds: 30 }, export: { max_rows: 1_000_000 } } } }),
  useUnsaved: () => undefined,
}));
const fixture: QueryResponse = {
  query_id: '00000000-0000-4000-8000-000000000001',
  columns: [{ name: 'phone', type: 'VARCHAR', masked: true }],
  rows: [['138****1111']], row_count: 1, truncated: true, truncated_by: 'rows', elapsed_ms: 7,
  applied: { filtered: true, summary: '服务端权限说明原文', datasets: [{ name: 'raw.orders', row_filtered: true, masked_columns: ['phone'] }] },
};

function base(method: string, path: string): unknown {
  if (method === 'GET' && path.startsWith('/me/permissions')) {
    return { features: [], attributes: [], datasets: { items: [{ id: '00000000-0000-4000-8000-000000000002',
      full_name: 'raw.orders', actions: ['discover', 'query', 'export'] }], total: 1 } };
  }
  if (method === 'GET' && path.startsWith('/queries/history')) return { items: [], total: 0 };
  throw new Error('unexpected request');
}
beforeEach(() => {
  fake.request.mockReset();
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(),
    removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('real query contract in SQL Console', () => {
  it('uses generated query shape, real UUID and server permission summary without guessing total', async () => {
    fake.request.mockImplementation(async (method, path) => method === 'POST' && path === '/queries' ? fixture : base(method, path));
    render(<Console />);
    fireEvent.change(screen.getByLabelText('SQL'), { target: { value: 'SELECT phone FROM raw.orders' } });
    fireEvent.click(screen.getByRole('button', { name: /运\s*行/ }));
    expect(await screen.findByText('服务端权限说明原文')).toBeTruthy();
    expect(await screen.findByText('138****1111')).toBeTruthy();
    expect(screen.getAllByText(/仅显示 1 行/).length).toBeGreaterThan(0);
    const call = fake.request.mock.calls.find(([method, path]) => method === 'POST' && path === '/queries');
    expect(call?.[2]?.body).toMatchObject({ sql: 'SELECT phone FROM raw.orders', context: 'console',
      query_id: expect.stringMatching(/^[0-9a-f-]+$/) });
    expect(screen.queryByText('共 1 行')).toBeNull();
  });
  it('keeps the original request open when cancellation admission is not confirmed', async () => {
    let resolveQuery: ((value: unknown) => void) | undefined;
    fake.request.mockImplementation((method, path) => {
      if (method === 'POST' && path === '/queries') return new Promise((resolve) => { resolveQuery = resolve; });
      if (method === 'POST' && /^\/queries\/[^/]+\/cancel$/.test(path)) return Promise.reject(new ApiError({ status: 404, code: 'query_not_found', message: 'not admitted' }));
      return Promise.resolve(base(method, path));
    });
    render(<Console />);
    fireEvent.change(screen.getByLabelText('SQL'), { target: { value: 'SELECT 1' } });
    fireEvent.click(screen.getByRole('button', { name: /运\s*行/ }));
    await waitFor(() => expect(resolveQuery).toBeDefined());
    const submission = fake.request.mock.calls.find(([method, path]) => method === 'POST' && path === '/queries');
    fireEvent.click(screen.getByRole('button', { name: '取消查询' }));
    expect(await screen.findByText('服务器未确认取消。查询可能继续运行，可选择停止本地等待。')).toBeTruthy();
    expect(fake.request.mock.calls.filter(([method,path]) => method === 'POST' && path.endsWith('/cancel'))).toHaveLength(2);
    expect(submission?.[2]?.signal?.aborted).toBe(false);
    expect(screen.queryByText('查询已取消。')).toBeNull();
    await act(async () => { resolveQuery?.(fixture); });
    expect(await screen.findByText('138****1111')).toBeTruthy();
  });
  it('posts actual cancellation before abort and displays original query_canceled response', async () => {
    let rejectQuery: ((reason: unknown) => void) | undefined;
    fake.request.mockImplementation((method, path) => {
      if (method === 'POST' && path === '/queries') return new Promise((_resolve, reject) => { rejectQuery = reject; });
      if (method === 'POST' && /^\/queries\/[^/]+\/cancel$/.test(path)) return Promise.resolve(undefined);
      return Promise.resolve(base(method, path));
    });
    render(<Console />);
    fireEvent.change(screen.getByLabelText('SQL'), { target: { value: 'SELECT 1' } });
    fireEvent.click(screen.getByRole('button', { name: /运\s*行/ }));
    await waitFor(() => expect(rejectQuery).toBeDefined());
    const submission = fake.request.mock.calls.find(([method,path]) => method === 'POST' && path === '/queries');
    const body = submission?.[2]?.body as { query_id: string };
    fireEvent.click(screen.getByRole('button', { name: '取消查询' }));
    await waitFor(() => expect(fake.request).toHaveBeenCalledWith('POST', `/queries/${body.query_id}/cancel`));
    expect(submission?.[2]?.signal?.aborted).toBe(false);
    expect(await screen.findByText('服务器已接受取消请求，等待查询结束。')).toBeTruthy();
    await act(async () => { rejectQuery?.(new ApiError({ status: 409, code: 'query_canceled', message: 'canceled' })); });
    expect(await screen.findByText('查询已取消。')).toBeTruthy();
  });
});
