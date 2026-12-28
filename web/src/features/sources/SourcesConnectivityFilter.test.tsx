import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import { Home } from '../../app/Home';
import type { Me } from '../../app/session';
import { Sources } from './Sources';
import type { Source, Sources as SourcesResult, Summary } from './types';

const mock = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: mock.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me }) }));

const me: Me = {
  user: { id: '00000000-0000-4000-8000-000000000001', name: '普通合成成员', email: 'member@example.invalid', identity: 'member' },
  tenant: { id: '00000000-0000-4000-8000-000000000002', name: '合成机构' },
  features: ['df.source.manage'],
  deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
  ai: { enabled: true, provider: 'fake' }, timezone: 'Asia/Shanghai', week_start: 'monday',
  limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
  zens: { web_url: 'https://main.example.invalid' },
  session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
  versions: { app: '0.1.0' }, notices: [],
};
function source(index: number, status: Source['connectivity']['status'], needsRetest = false): Source {
  return {
    id: '00000000-0000-4000-8000-' + String(index + 100).padStart(12, '0'),
    key: 'synthetic_' + String(index), name: '合成数据源 ' + String(index),
    type: 'postgresql', description: '', config: {}, config_redacted: false,
    credentials: {}, allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30,
    lifecycle: 'enabled',
    connectivity: {
      status, category: status === 'failed' ? 'auth_failed' : status,
      needs_retest: needsRetest,
      checked_at: status === 'unknown' ? null : '2026-12-24T00:00:00Z',
      config_version_tested: status === 'unknown' ? null : 2,
    },
    discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: 2, truncated: false },
    config_version: needsRetest ? 3 : 2,
    owner: { id: me.user.id, name: me.user.name },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T12:00:00Z',
    network: { mode: 'direct' }, my_actions: ['discover'],
  };
}
const failed = Array.from({ length: 21 }, (_, index) => source(index, 'failed', index === 20));
const records = [...failed, source(21, 'ok'), source(22, 'unknown')];
const summary: Summary = {
  by_lifecycle: { enabled: 23, draft: 0, disabled: 0 },
  connectivity_failed: 21, discovery_stale: 0, total: 23,
};
function page(path: string): SourcesResult {
  const params = new URLSearchParams(path.split('?')[1]);
  const connectivity = params.get('connectivity');
  const filtered = records.filter((item) => !connectivity || item.connectivity.status === connectivity);
  const offset = Number(params.get('offset') ?? 0), limit = Number(params.get('limit') ?? 20);
  return { items: filtered.slice(offset, offset + limit), total: filtered.length };
}
beforeEach(() => {
  mock.request.mockReset().mockImplementation(async (_method, path) => {
    if (path === '/sources/summary') return summary;
    if (path === '/jobs?mine=true&limit=10') return { items: [], total: 0 };
    if (path.startsWith('/sources?')) return page(path);
    throw new Error('Unexpected synthetic request: ' + path);
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(mock.request.mock.calls.every(([method, path]) =>
    method === 'GET' && (path === '/sources/summary' || path === '/jobs?mine=true&limit=10' || path.startsWith('/sources?')),
  )).toBe(true);
  vi.unstubAllGlobals();
});
function LocationControls(): ReactElement {
  const location = useLocation(), navigate = useNavigate();
  return <>
    <output data-testid="source-filter-location">{location.pathname + location.search}</output>
    <button onClick={() => navigate(-1)}>返回数据源筛选</button>
  </>;
}
function mount(entry: string): void {
  render(<MemoryRouter initialEntries={[entry]}>
    <Routes><Route path="/" element={<Home />} /><Route path="/sources" element={<Sources />} /></Routes>
    <LocationControls />
  </MemoryRouter>);
}
function locationParams(): Record<string, string> {
  const location = screen.getByTestId('source-filter-location').textContent ?? '';
  return Object.fromEntries(new URLSearchParams(location.split('?')[1]));
}

it('opens the recorded home failure count, keeps its filter across pages and includes historical failures', async () => {
  mount('/');
  const link = await screen.findByRole('link', { name: '查看已记录连通失败的数据源（含待重测）' });
  expect(link.getAttribute('href')).toBe('/sources?connectivity=failed');
  expect(link.textContent).toContain('21');
  fireEvent.click(link);
  await screen.findByText('合成数据源 0');
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=20&offset=0&sort=name&connectivity=failed', expect.objectContaining({ signal: expect.anything() }));
  expect(screen.queryByText('合成数据源 21')).toBeNull();
  expect(screen.queryByText('合成数据源 22')).toBeNull();
  expect(screen.getByText('连通筛选依据已记录的状态，包含待重测历史结果，不代表当前探测。')).toBeTruthy();

  fireEvent.click(screen.getByTitle('2'));
  await screen.findByText('合成数据源 20');
  expect(screen.getByText('上次测试：认证失败')).toBeTruthy();
  expect(screen.getByText('连通：待重测')).toBeTruthy();
  expect(locationParams()).toEqual({ connectivity: 'failed', limit: '20', offset: '20' });
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=20&offset=20&sort=name&connectivity=failed', expect.objectContaining({ signal: expect.anything() }));

  fireEvent.click(screen.getByRole('button', { name: '清除连通筛选' }));
  await screen.findByText('合成数据源 0');
  expect(locationParams()).toEqual({ limit: '20' });
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=20&offset=0&sort=name', expect.objectContaining({ signal: expect.anything() }));
  expect(screen.queryByRole('button', { name: '清除连通筛选' })).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: '返回数据源筛选' }));
  await screen.findByText('合成数据源 20');
  expect(locationParams()).toEqual({ connectivity: 'failed', limit: '20', offset: '20' });
  expect(screen.getByText('连通：待重测')).toBeTruthy();
});

it.each([
  ['unknown', '未知', '合成数据源 22'],
  ['ok', '已记录通过', '合成数据源 21'],
  ['failed', '已记录失败', '合成数据源 0'],
] as const)('restores the shareable %s connectivity filter from its URL', async (status, label, name) => {
  mount('/sources?connectivity=' + status);
  await screen.findByText(name);
  expect(screen.getByText(label, { selector: '.ant-select-selection-item' })).toBeTruthy();
  expect(mock.request).toHaveBeenCalledTimes(1);
  expect(mock.request).toHaveBeenCalledWith('GET', '/sources?limit=20&offset=0&sort=name&connectivity=' + status, expect.objectContaining({ signal: expect.anything() }));
});

it('resets the page when choosing or clearing connectivity and preserves other source filters and history', async () => {
  mount('/sources?q=synthetic&type=postgresql&lifecycle=enabled&sort=-updated_at&limit=50&offset=50&view=compact');
  await waitFor(() => expect(document.querySelector('.ant-spin-spinning')).toBeNull());
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=50&offset=50&sort=-updated_at&q=synthetic&type=postgresql&lifecycle=enabled', expect.objectContaining({ signal: expect.anything() }));
  fireEvent.mouseDown(screen.getByRole('combobox', { name: '连通状态' }));
  fireEvent.click(await screen.findByTitle('已记录失败'));
  await screen.findByText('合成数据源 0');
  expect(locationParams()).toEqual({ q: 'synthetic', type: 'postgresql', lifecycle: 'enabled', sort: '-updated_at', limit: '50', view: 'compact', connectivity: 'failed' });
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=50&offset=0&sort=-updated_at&q=synthetic&type=postgresql&lifecycle=enabled&connectivity=failed', expect.objectContaining({ signal: expect.anything() }));
  fireEvent.click(screen.getByRole('button', { name: '清除连通筛选' }));
  await screen.findByText('合成数据源 21');
  expect(locationParams()).toEqual({ q: 'synthetic', type: 'postgresql', lifecycle: 'enabled', sort: '-updated_at', limit: '50', view: 'compact' });
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=50&offset=0&sort=-updated_at&q=synthetic&type=postgresql&lifecycle=enabled', expect.objectContaining({ signal: expect.anything() }));

  fireEvent.click(screen.getByRole('button', { name: '返回数据源筛选' }));
  await screen.findByRole('button', { name: '清除连通筛选' });
  expect(locationParams().connectivity).toBe('failed');
  await waitFor(() => expect(screen.queryByText('合成数据源 21')).toBeNull());
});

it('preserves the exact old default list request when no connectivity filter is present', async () => {
  mount('/sources');
  await screen.findByText('合成数据源 0');
  expect(mock.request).toHaveBeenCalledTimes(1);
  expect(mock.request).toHaveBeenCalledWith('GET', '/sources?limit=20&offset=0&sort=name', expect.objectContaining({ signal: expect.anything() }));
  expect(screen.getByText('全部连通状态')).toBeTruthy();
  expect(screen.queryByRole('button', { name: '清除连通筛选' })).toBeNull();
});

it('keeps a zero recorded failure count navigable without running a connection check', async () => {
  mock.request.mockImplementation(async (_method, path) => {
    if (path === '/sources/summary') return { ...summary, connectivity_failed: 0 };
    if (path === '/jobs?mine=true&limit=10') return { items: [], total: 0 };
    if (path.startsWith('/sources?')) return { items: [], total: 0 };
    throw new Error('Unexpected synthetic request: ' + path);
  });
  mount('/');
  const link = await screen.findByRole('link', { name: '查看已记录连通失败的数据源（含待重测）' });
  expect(link.textContent).toContain('0');
  fireEvent.click(link);
  await screen.findByText('没有符合条件的数据源');
  await waitFor(() => expect(document.querySelector('.ant-spin-spinning')).toBeNull());
  expect(locationParams()).toEqual({ connectivity: 'failed' });
  expect(mock.request).toHaveBeenLastCalledWith('GET', '/sources?limit=20&offset=0&sort=name&connectivity=failed', expect.objectContaining({ signal: expect.anything() }));
});
