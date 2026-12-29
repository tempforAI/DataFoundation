import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { RouterProvider } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../api/client';
import type { RequestOptions } from '../api/client';
import type { components } from '../api/schema';
import { createAppRouter } from './router';
import type { Me } from './session';

const fake = vi.hoisted(() => ({
  me: undefined as Me | undefined,
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../api/client'), request: fake.request,
}));

function member(features: string[]): Me {
  return {
    user: { id: '00000000-0000-4000-8000-000000000101', name: '合成普通成员', email: 'startup@example.invalid', identity: 'member' },
    tenant: { id: '00000000-0000-4000-8000-000000000102', name: '首屏合成机构' },
    features,
    deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: true, provider: 'fake' },
    timezone: 'Asia/Shanghai', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 20, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: 'https://main.example.invalid' },
    session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
const limits: components['schemas']['LimitsView'] = {
  platform: {
    web: { max_rows: 20, timeout_seconds: 30, max_bytes: 33554432 },
    sql: { max_rows: 10000, timeout_seconds: 30, max_bytes: 33554432 },
    export: { max_rows: 1000000, timeout_seconds: 300, max_bytes: 1073741824 },
    agent: { max_rows: 200, timeout_seconds: 10, max_bytes: 262144 },
    dashboard: { max_rows: 10000, timeout_seconds: 30, max_bytes: 33554432 },
  },
  tenant: { web: null, sql: null, export: null, agent: null, dashboard: null },
  minimum: {
    web: { max_rows: 1, timeout_seconds: 1, max_bytes: 2 },
    sql: { max_rows: 1, timeout_seconds: 1, max_bytes: 2 },
    export: { max_rows: 1, timeout_seconds: 1, max_bytes: 10000 },
  },
  editable_channels: ['web', 'sql', 'export'],
  read_only_reasons: { agent: '未装配', dashboard: '未装配', concurrency_per_member: '未装配' },
  unsupported_existing: false, access_log_retention_days: 180,
};
const usage: components['schemas']['UsageView'] = {
  lake_enabled: false, lake_bytes_used: null, lake_quota_bytes: null, lake_table_count: null,
  lake_table_limit: null, file_bytes_used: 1024, file_quota_bytes: null,
  usage_updated_at: null, file_usage_source: 'tenant_metadata',
};
const allowed = new Set([
  '/me', '/jobs?mine=true&status=running&limit=1', '/notifications?unread=true&limit=1',
  '/jobs?mine=true&limit=10', '/settings/limits', '/settings/usage',
]);

beforeEach(() => {
  fake.me = member(['df.settings.manage']);
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method !== 'GET' || !allowed.has(path)) throw new Error('Only the existing ordinary page GETs are allowed');
    if (path === '/me') return fake.me;
    if (path === '/settings/limits') return limits;
    if (path === '/settings/usage') return usage;
    if (path.startsWith('/notifications?')) return { items: [], total: 0, unread_count: 0 };
    return { items: [], total: 0 };
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request.mock.calls.length).toBeGreaterThan(0);
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && allowed.has(path))).toBe(true);
  expect(fake.request.mock.calls.some(([method]) => method !== 'GET')).toBe(false);
  vi.unstubAllGlobals();
});

async function withRoute(path: string, verify: (router: ReturnType<typeof createAppRouter>) => Promise<void>): Promise<void> {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', path);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try { await verify(router); }
  finally {
    page.unmount();
    router.dispose();
    window.history.replaceState(null, '', previous);
  }
}

it('keeps the actual initial Home present and requests its original data before opening Settings', async () => {
  await withRoute('/app/', async router => {
    await screen.findByRole('heading', { name: '首页概览' });
    await screen.findByText('暂无最近任务');
    expect(screen.getByRole('heading', { name: '数据基座' })).toBeTruthy();
    expect(screen.getByText('首屏合成机构 · 合成普通成员')).toBeTruthy();
    expect(screen.getByText('单次查询最大行数')).toBeTruthy();
    expect(fake.request.mock.calls.some(([, path]) => path === '/jobs?mine=true&limit=10')).toBe(true);
    expect(fake.request.mock.calls.filter(([, path]) => path.startsWith('/settings/'))).toHaveLength(0);
    fireEvent.click(screen.getByRole('link', { name: '基本设置与限额' }));
    await screen.findByRole('heading', { name: '基本设置与限额' });
    await screen.findByText('当前未启用 / 暂无计量');
    expect(window.location.pathname).toBe('/app/settings/general');
    expect(screen.getByLabelText('SQL 控制台 最大行数')).toBeTruthy();
    expect(fake.request.mock.calls.filter(([, path]) => path === '/settings/limits')).toHaveLength(1);
    expect(fake.request.mock.calls.filter(([, path]) => path === '/settings/usage')).toHaveLength(1);
    await act(async () => { await router.navigate('/'); });
    await screen.findByRole('heading', { name: '首页概览' });
    await waitFor(() => expect(window.location.pathname).toBe('/app/'));
    expect(screen.queryByRole('heading', { name: '基本设置与限额' })).toBeNull();
    expect(fake.request.mock.calls.filter(([, path]) => path === '/settings/limits')).toHaveLength(1);
  });
});

it('keeps the original authorized direct Settings route and real read-only metadata', async () => {
  await withRoute('/app/settings/general', async () => {
    await screen.findByRole('heading', { name: '基本设置与限额' });
    await screen.findByText('当前未启用 / 暂无计量');
    expect(window.location.pathname).toBe('/app/settings/general');
    expect(screen.getByText('业务时区（主程序）')).toBeTruthy();
    expect(screen.getByText('Asia/Shanghai')).toBeTruthy();
    expect(screen.getByRole('button', { name: '保存租户限额' }).hasAttribute('disabled')).toBe(true);
    expect(fake.request.mock.calls.filter(([, path]) => path === '/settings/limits')).toHaveLength(1);
    expect(fake.request.mock.calls.filter(([, path]) => path === '/settings/usage')).toHaveLength(1);
    expect(fake.request.mock.calls.some(([, path]) => path === '/jobs?mine=true&limit=10')).toBe(false);
  });
});

it('keeps the original Guard on an ordinary direct route without granting Settings', async () => {
  fake.me = member([]);
  await withRoute('/app/settings/general', async () => {
    await screen.findByText('你没有进入此页面的权限');
    expect(window.location.pathname).toBe('/app/settings/general');
    expect(screen.queryByRole('heading', { name: '基本设置与限额' })).toBeNull();
    expect(screen.queryByLabelText('SQL 控制台 最大行数')).toBeNull();
    expect(fake.request.mock.calls.filter(([, path]) => path.startsWith('/settings/'))).toHaveLength(0);
    expect(screen.queryByRole('link', { name: '基本设置与限额' })).toBeNull();
  });
});
