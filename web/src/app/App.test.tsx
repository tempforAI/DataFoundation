import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from './App';
import { Home } from './Home';
import type { Me } from './session';
import { cleanTarget, mainLink, nextLogin } from './sessionUrl';
import { pageAccess, PAGES, visiblePages } from './navigation';

const me: Me = {
  user: { id: 'u', name: '演示成员', email: 'demo@example.invalid', identity: 'member' },
  tenant: { id: 't', name: '演示机构' },
  features: ['df.sql.use', 'df.catalog.view', 'df.action.manage'],
  deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
  ai: { enabled: true, provider: 'fake' },
  timezone: 'Asia/Shanghai', week_start: 'monday',
  limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
  zens: { web_url: 'https://main.example.invalid' },
  session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
  versions: { app: '0.1.0' }, notices: [],
};
beforeEach(() => {
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => vi.unstubAllGlobals());

describe('App actual session contract', () => {
  it('fetches me before rendering shell and never displays undelivered/unauthorized navigation', async () => {
    const network = vi.fn(async (path: string) => new Response(JSON.stringify(
      path.startsWith('/api/v1/jobs?') ? {items:[],total:2} :
      path.startsWith('/api/v1/notifications?') ? {items:[],total:1,unread_count:1} : me
    ), { status: 200 }));
    vi.stubGlobal('fetch', network);
    render(<MemoryRouter><Routes><Route path="/" element={<App />}><Route index element={<Home />} /></Route></Routes></MemoryRouter>);
    expect(await screen.findByRole('heading', { name: '数据基座' })).toBeTruthy();
    expect(screen.getByText('演示机构 · 演示成员')).toBeTruthy();
    expect((screen.getByRole('link', { name: '回到主程序' }) as HTMLAnchorElement).href).toBe('https://main.example.invalid/');
    expect(screen.getAllByText('SQL 控制台').length).toBeGreaterThan(0);
    expect(screen.queryByText('数据源')).toBeNull();
    expect(screen.queryByText('主数据同步')).toBeNull();
    expect(screen.queryByText('基本设置与限额')).toBeNull();
    expect(network.mock.calls[0]?.[0]).toBe('/api/v1/me');
    expect(await screen.findByRole('link',{name:/任务中心.*2/})).toBeTruthy();
    expect(await screen.findByRole('link',{name:/通知中心.*1/})).toBeTruthy();
  });
});

describe('local return path and loop', () => {
  it('preserves benign return path/query, stops third redirect in 60s, removes only markers', () => {
    const first = nextLogin('/app/sql', '?tab=one', 100000);
    const target1 = new URL(first ?? '', 'https://df.invalid').searchParams.get('target') ?? '';
    const u1 = new URL(target1, 'https://df.invalid');
    expect(u1.pathname).toBe('/app/sql');
    expect(u1.searchParams.get('tab')).toBe('one');
    const second = nextLogin(u1.pathname, u1.search, 100001);
    const u2 = new URL(new URL(second ?? '', 'https://df.invalid').searchParams.get('target') ?? '', 'https://df.invalid');
    expect(nextLogin(u2.pathname, u2.search, 100002)).toBeNull();
    expect(nextLogin(u2.pathname, u2.search, 160002)).not.toBeNull();
    expect(cleanTarget(u2.pathname, u2.search)).toBe('/app/sql?tab=one');
  });
  it('rejects foreign/traversal links and never presents javascript credentials as main links', () => {
    for (const path of ['//bad.example', '/app/../secret', '/api/v1/me', '/app/%2e%2e/private']) {
      const next = new URL(nextLogin(path, '', 100) ?? '', 'https://df.invalid');
      expect(next.searchParams.get('target')?.startsWith('/app/?')).toBe(true);
    }
    expect(mainLink('javascript:alert(1)')).toBeUndefined();
    expect(mainLink('https://user:pass@example.invalid')).toBeUndefined();
  });
  it('uses one permission/tier guard for navigation and direct paths', () => {
    const sql = PAGES.find((p) => p.path === '/sql');
    const sync = PAGES.find((p) => p.path === '/pipeline/syncs');
    if (!sql || !sync) throw new Error('missing page');
    expect(pageAccess(me, sql)).toBe('allowed');
    expect(pageAccess({ ...me, features: [] }, sql)).toBe('forbidden');
    expect(pageAccess(me, sync)).toBe('tier');
    expect(visiblePages({ ...me, features: [] }).map((p) => p.path)).toEqual(['/', '/me/permissions']);
  });
});
