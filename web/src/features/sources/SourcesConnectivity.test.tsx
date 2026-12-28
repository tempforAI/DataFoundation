import { cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { Sources } from './Sources';
import type { Source, Sources as SourcesResult } from './types';

const mock = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('../../api/client', async () => ({ ...await vi.importActual<typeof ClientModule>('../../api/client'), request: mock.request }));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: { timezone: 'UTC' } }) }));

function source(lastDigit: string, key: string, name: string, connectivity: Source['connectivity']): Source {
  return {
    id: '00000000-0000-4000-8000-00000000000' + lastDigit,
    key, name, type: 'postgresql', description: '', config: {}, config_redacted: false,
    credentials: {}, allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30,
    lifecycle: 'enabled', connectivity,
    discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: 2, truncated: false },
    config_version: connectivity.needs_retest ? 3 : 2,
    owner: { id: '00000000-0000-4000-8000-000000000010', name: '演示负责人' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T12:00:00Z',
    network: { mode: 'direct' }, my_actions: ['discover'],
  };
}

function connectivity(status: Source['connectivity']['status'], category: string, needs_retest = false): Source['connectivity'] {
  return { status, category, needs_retest, checked_at: '2026-12-24T00:00:00Z', config_version_tested: 2 };
}

beforeEach(() => {
  mock.request.mockReset();
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function show(items: Source[]): void {
  const response: SourcesResult = { items, total: items.length };
  mock.request.mockResolvedValue(response);
  render(<MemoryRouter initialEntries={['/sources']}><Sources /></MemoryRouter>);
}

async function nameCell(value: Source): Promise<ReturnType<typeof within>> {
  const name = await screen.findByText(value.name);
  const cell = name.closest('td');
  if (!cell) throw new Error('Expected the source name cell');
  const scope = within(cell);
  expect(scope.getByRole('link').getAttribute('href')).toBe('/sources/' + value.id);
  expect(scope.getByText(value.key)).toBeTruthy();
  return scope;
}

function expectOriginalRead(): void {
  expect(mock.request).toHaveBeenCalledTimes(1);
  expect(mock.request).toHaveBeenCalledWith('GET', '/sources?limit=20&offset=0&sort=name', expect.objectContaining({ signal: expect.anything() }));
}

it('shows recorded connectivity categories beside source names and distinguishes historical tests', async () => {
  const current = source('1', 'orders', '演示订单源', connectivity('failed', 'auth_failed'));
  const prior = source('2', 'reports', '演示报表源', connectivity('failed', 'connect_timeout', true));
  const healthy = source('3', 'stock', '演示库存源', connectivity('ok', 'ok'));
  show([current, prior, healthy]);
  const currentCell = await nameCell(current);
  expect(currentCell.getByText('认证失败')).toBeTruthy();
  const priorCell = await nameCell(prior);
  expect(priorCell.getByText('上次测试：连接超时')).toBeTruthy();
  const healthyCell = await nameCell(healthy);
  expect(healthyCell.queryByText(/连通失败|认证失败|上次测试/)).toBeNull();
  expect(screen.getByText('连通：失败')).toBeTruthy();
  expect(screen.getByText('连通：待重测')).toBeTruthy();
  expect(screen.getByText('连通：通过')).toBeTruthy();
  expectOriginalRead();
});

it('uses a generic label for unclassified recorded connectivity failures', async () => {
  const unknown = source('4', 'archive', '演示归档源', connectivity('failed', 'unknown'));
  const empty = source('5', 'history', '演示历史源', connectivity('failed', '', true));
  show([unknown, empty]);
  expect((await nameCell(unknown)).getByText('连通失败（未分类）')).toBeTruthy();
  expect((await nameCell(empty)).getByText('上次测试：连通失败（未分类）')).toBeTruthy();
  expectOriginalRead();
});
