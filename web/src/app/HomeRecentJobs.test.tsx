import { cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../api/client';
import type { RequestOptions } from '../api/client';
import type { Job } from '../features/tasks/workModel';
import { Home } from './Home';
import type { Me } from './session';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../api/client'), request: fake.request,
}));
vi.mock('./session', () => ({ useSession: () => ({ me }) }));

const me: Me = {
  user: { id: '00000000-0000-4000-8000-000000000001', name: '普通合成成员', email: 'member@example.invalid', identity: 'member' },
  tenant: { id: '00000000-0000-4000-8000-000000000002', name: '合成机构' },
  features: ['df.sql.use', 'df.catalog.view'],
  deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
  ai: { enabled: true, provider: 'fake' },
  timezone: 'Asia/Shanghai', week_start: 'monday',
  limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
  zens: { web_url: 'https://main.example.invalid' },
  session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
  versions: { app: '0.1.0' }, notices: [],
};
// Historical jobs requested by this member; current feature grants do not imply permission to run them again.
const kinds = [
  ['export_run', '查询导出', 'export'],
  ['source_discovery', '数据源发现', 'source'],
  ['file_ingest', '文件解析或落地', 'file_version'],
  ['ai_catalog', '智能编目', 'dataset'],
  ['audit_export_run', '审计导出', 'export'],
  ['master_sync', '主数据同步', 'master_sync'],
  ['export_run', '查询导出', 'export'],
  ['file_ingest', '文件解析或落地', 'file_version'],
  ['audit_export_run', '审计导出', 'export'],
  ['ai_catalog', '智能编目', 'dataset'],
] as const;
const jobs: Job[] = kinds.map(([kind, kind_label, type], index): Job => {
  const targetId = '00000000-0000-4000-8000-' + String(index + 100).padStart(12, '0');
  const exportId = type === 'export' ? targetId : null;
  const runAt = new Date(Date.UTC(2026, 11, 24, 0, 10 - index)).toISOString();
  return {
    id: '00000000-0000-4000-8000-' + String(index + 10).padStart(12, '0'),
    kind, kind_label, target: { type, id: targetId },
    status: index === 0 ? 'running' : 'done',
    attempts: 1, max_attempts: exportId === null ? 4 : 1,
    run_at: runAt, started_at: runAt,
    finished_at: index === 0 ? null : new Date(Date.UTC(2026, 11, 24, 0, 10 - index, 30)).toISOString(),
    progress: null, result: null, last_error: '', requested_by: me.user.id,
    cancelable: index === 0, result_link: null, export_id: exportId,
  };
});

beforeEach(() => {
  fake.request.mockReset().mockResolvedValue({ items: jobs, total: 23 });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request).toHaveBeenCalledTimes(1);
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && path === '/jobs?mine=true&limit=10')).toBe(true);
  vi.unstubAllGlobals();
});

function mount(): void {
  render(<MemoryRouter><Home /></MemoryRouter>);
}
function recentCard(): HTMLElement {
  const card = screen.getByText('我的最近任务').closest('.ant-card');
  if (!(card instanceof HTMLElement)) throw new Error('Missing recent jobs card');
  return card;
}

it('shows the ten returned own jobs in server order without changing the existing home cards', async () => {
  mount();
  await screen.findByText('数据源发现');
  const card = recentCard();
  const rows = within(card).getAllByRole('listitem');
  expect(rows).toHaveLength(10);
  jobs.forEach((job, index) => {
    const row = rows[index];
    if (!row) throw new Error('Missing synthetic job row');
    expect(within(row).getByText(job.kind_label)).toBeTruthy();
    expect(within(row).getByText(index === 0 ? '运行' : '成功')).toBeTruthy();
  });
  expect(fake.request).toHaveBeenCalledWith('GET', '/jobs?mine=true&limit=10', expect.objectContaining({ signal: expect.anything() }));
  expect(within(card).getByRole('link', { name: '查看任务中心' })).toHaveProperty('pathname', '/tasks');
  expect(screen.getByRole('heading', { name: '首页概览' })).toBeTruthy();
  expect(screen.getByText('已授予功能')).toBeTruthy();
  expect(screen.getByText('单次查询最大行数')).toBeTruthy();
  expect(screen.getByText('后台执行器')).toBeTruthy();
  expect(screen.getByText('快捷入口')).toBeTruthy();
  expect(screen.getByRole('link', { name: 'SQL 控制台' })).toHaveProperty('pathname', '/sql');
});

it('shows an honest empty recent jobs card while keeping the task centre link', async () => {
  fake.request.mockResolvedValue({ items: [], total: 0 });
  mount();
  await screen.findByText('暂无最近任务');
  const card = recentCard();
  expect(within(card).queryAllByRole('listitem')).toHaveLength(0);
  expect(within(card).getByRole('link', { name: '查看任务中心' })).toHaveProperty('pathname', '/tasks');
  expect(screen.getByRole('heading', { name: '首页概览' })).toBeTruthy();
  expect(screen.getByText('快捷入口')).toBeTruthy();
  expect(fake.request).toHaveBeenCalledWith('GET', '/jobs?mine=true&limit=10', expect.objectContaining({ signal: expect.anything() }));
});
