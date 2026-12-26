import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { RequestOptions } from '../../api/client';
import type * as ClientModule from '../../api/client';
import { MyPermissions } from './MyPermissions';

const fake = vi.hoisted(() => ({ request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>() }));
vi.mock('../../api/client', async () => ({
  ...(await vi.importActual<typeof ClientModule>('../../api/client')),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: { features: ['df.catalog.view'] } }) }));
beforeEach(() => {
  fake.request.mockReset();
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(),
    removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('renders only discoverable resources and visible/ masked self explanation columns', async () => {
  fake.request.mockImplementation(async (method, path) => {
    if (method === 'GET' && path === '/permission-catalog') return { items: [{ key: 'df.catalog.view', name: '数据目录', covers: '目录', phase: '一' }] };
    if (method === 'GET' && path.startsWith('/me/permissions')) return {
      features: ['df.catalog.view'], attributes: [], datasets: { items: [
        { id: '00000000-0000-4000-8000-000000000001', full_name: 'raw.orders', actions: ['discover', 'query'] },
        { id: '00000000-0000-4000-8000-000000000002', full_name: 'raw.hidden', actions: [] },
      ], total: 1 },
    };
    if (method === 'POST' && path === '/me/permissions/explain') return {
      rows_text: '按授权范围过滤', columns: [
        { name: 'code', rule: 'visible' }, { name: 'phone', rule: 'mask' }, { name: 'hidden_secret', rule: 'hidden' },
      ],
    };
    throw new Error('unexpected request');
  });
  render(<MemoryRouter><MyPermissions /></MemoryRouter>);
  expect(await screen.findByText('raw.orders')).toBeTruthy();
  expect(screen.queryByText('raw.hidden')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '查看行列权限' }));
  expect(await screen.findByText('按授权范围过滤')).toBeTruthy();
  expect(screen.getByText('phone')).toBeTruthy();
  expect(screen.queryByText('hidden_secret')).toBeNull();
  const explain = fake.request.mock.calls.find(([method, path]) => method === 'POST' && path === '/me/permissions/explain');
  expect(explain?.[2]?.body).toEqual({ dataset: '00000000-0000-4000-8000-000000000001', channel: 'web' });
});
