import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, RouterProvider, Routes, useLocation } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import { createAppRouter } from '../../app/router';
import { SessionProvider, useSession } from '../../app/session';
import type { Me } from '../../app/session';
import { Tasks } from '../tasks/Tasks';
import type { Job } from '../tasks/workModel';
import { Dataset } from './Dataset';
import { Suggestions } from './Suggestions';

type DatasetDetail = components['schemas']['DatasetDetail'];
type Suggestion = components['schemas']['SuggestionOut'];
type Receipt = { job_id: string };
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));

const DATASET = '00000000-0000-4000-8000-000000000100';
const OTHER = '00000000-0000-4000-8000-000000000101';
const JOB = '00000000-0000-4000-8000-0000000003ab';
const SUGGESTION = '00000000-0000-4000-8000-000000000400';
const SCOPE = '/catalog/suggestions?dataset_id=' + DATASET + '&status=pending&limit=50';
const SUBMIT = '/catalog/datasets/raw.orders/ai-describe';
const TRACK = '在任务中心查看进度';
const REVIEW = '查看本表待审建议';

function member(): Me {
  return {
    user: { id: 'handoff-user', name: '合成成员', email: 'handoff@example.invalid', identity: 'member' },
    tenant: { id: 'handoff-tenant', name: '合成机构' },
    features: ['df.catalog.view', 'df.dataset.manage'],
    deployment: { mode: 'single', tier: 1, worker: true, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: true, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function dataset(id = DATASET): DatasetDetail {
  const name = id === DATASET ? 'orders' : 'returns';
  return {
    id, space: 'raw', name, full_name: 'raw.' + name, label: '合成订单', description: '公开普通合成说明',
    row_meaning: '每行一笔合成订单', kind: 'lake', storage: 'file_snapshot', origin: 'upload',
    api_only: false, source: null, owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成成员' },
    primary_key: [], required_filters: [], row_estimate: 1, large_table: false,
    freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false }, quality_status: 'unknown',
    schema_drift: null, upstream_deleted: false, my_actions: ['discover', 'manage'],
    policy_version: null, source_config_version: null, columns: [],
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  };
}
function job(patch: Partial<Job> = {}): Job {
  return {
    id: JOB, kind: 'ai_catalog', kind_label: '智能编目', target: { type: 'dataset', id: DATASET },
    status: 'pending', attempts: 0, max_attempts: 4, run_at: '2026-12-24T00:00:00Z',
    started_at: null, finished_at: null, progress: null, result: null, last_error: '',
    requested_by: null, cancelable: false, result_link: null, export_id: null, ...patch,
  };
}
function suggestion(): Suggestion {
  return {
    id: SUGGESTION, dataset: { id: DATASET, name: 'raw.orders' }, column_name: null, field: 'label',
    current_value: '合成订单', suggested_value: '待人工核对的合成名称', source: 'rule', confidence: 1,
    evidence: '本次正常合成任务返回的普通文字建议', status: 'pending', created_at: '2026-12-24T00:00:00Z',
  };
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
let me: Me;
let current: Job;
let receipt: Receipt;
let delayed: ReturnType<typeof deferred<Receipt>> | null;
let unexpected: string[];
function writes(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
function jobReads(): number {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/jobs/' + JOB).length;
}
beforeEach(() => {
  me = member(); current = job(); receipt = { job_id: JOB }; delayed = null; unexpected = [];
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET') {
      if (path === '/me') return me;
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/datasets/' + DATASET) return dataset();
      if (path === '/datasets/' + OTHER) return dataset(OTHER);
      if (path === '/jobs/' + JOB) return { ...current, target: { ...current.target } };
      if (path.startsWith('/jobs?')) {
        const params = new URLSearchParams(path.slice(path.indexOf('?') + 1));
        if (params.get('mine') === 'true' && params.get('limit') === '30' && params.get('offset') === '0'
          && [...params.keys()].every(key => ['mine', 'limit', 'offset'].includes(key))) {
          return { items: [{ ...current, target: { ...current.target } }], total: 1 };
        }
      }
      if (path === SCOPE) return { items: [suggestion()], total: 1 };
    }
    if (method === 'POST' && path === SUBMIT) return delayed ? delayed.promise : receipt;
    unexpected.push(method + ' ' + path);
    throw new Error('Unexpected request outside the ordinary synthetic catalog task handoff');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(writes().every(([method, path]) => method === 'POST' && path === SUBMIT)).toBe(true);
  expect(writes().length).toBeLessThanOrEqual(1);
  vi.unstubAllGlobals();
});

function Tools(): ReactElement {
  const location = useLocation();
  const session = useSession();
  return <>
    <output data-testid="handoff-route">{location.pathname + location.search}</output>
    <output data-testid="handoff-user">{session.me.tenant.id + '/' + session.me.user.id + '/' + session.me.features.join(',')}</output>
    <Link to={'/datasets/' + OTHER}>另一张合成表</Link>
    <button onClick={() => { void session.refresh(); }}>刷新合成身份</button>
  </>;
}
function mount(entry = '/datasets/' + DATASET): void {
  render(<SessionProvider><MemoryRouter initialEntries={[entry]}><Tools /><Routes>
    <Route path="/datasets/:id" element={<Dataset />} />
    <Route path="/tasks" element={<Tasks />} />
    <Route path="/catalog/suggestions" element={<Suggestions />} />
  </Routes></MemoryRouter></SessionProvider>);
}
async function submit(): Promise<void> {
  const button = await screen.findByRole('button', { name: '生成编目建议' });
  expect(writes()).toHaveLength(0);
  fireEvent.click(button);
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0]).toEqual(['POST', SUBMIT]);
}
async function openedTask(): Promise<void> {
  await screen.findByRole('button', { name: '刷新真实状态' });
  await waitFor(() => expect(jobReads()).toBeGreaterThan(0));
}
async function resolveReceipt(pending: ReturnType<typeof deferred<Receipt>>): Promise<void> {
  await act(async () => { pending.resolve({ job_id: JOB }); });
}

it('follows the real accepted catalog task through production routes and opens only its completed review scope', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/datasets/' + DATASET);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await submit();
    await screen.findByText('编目任务已提交', { exact: true });
    const track = await screen.findByRole('link', { name: TRACK });
    expect(track.getAttribute('href')).toBe('/app/tasks?job=' + JOB);
    expect(jobReads()).toBe(0);
    fireEvent.click(track);
    await openedTask();
    expect(window.location.pathname + window.location.search).toBe('/app/tasks?job=' + JOB);
    expect(screen.queryByRole('link', { name: REVIEW })).toBeNull();
    expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === SCOPE)).toBe(false);
    current = job({ status: 'running', started_at: '2026-12-24T00:00:01Z' });
    const beforeRunning = jobReads();
    fireEvent.click(screen.getByRole('button', { name: '刷新真实状态' }));
    await waitFor(() => expect(jobReads()).toBeGreaterThan(beforeRunning));
    await screen.findAllByText('运行', { exact: true });
    expect(screen.queryByRole('link', { name: REVIEW })).toBeNull();
    expect(writes()).toHaveLength(1);
    current = job({ status: 'done', attempts: 1, started_at: '2026-12-24T00:00:01Z', finished_at: '2026-12-24T00:00:02Z', result_link: '/app/datasets/' + DATASET });
    fireEvent.click(screen.getByRole('button', { name: '刷新真实状态' }));
    const review = await screen.findByRole('link', { name: REVIEW });
    expect(review.getAttribute('href')).toBe('/app/catalog/suggestions?dataset_id=' + DATASET);
    expect(screen.getByRole('link', { name: '查看目标对象' }).getAttribute('href')).toBe('/app/datasets/' + DATASET);
    fireEvent.click(review);
    await screen.findByRole('heading', { name: '本表编目建议' });
    await screen.findByRole('checkbox', { name: '选择建议 ' + SUGGESTION });
    expect(window.location.pathname + window.location.search).toBe('/app/catalog/suggestions?dataset_id=' + DATASET);
    expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === SCOPE)).toHaveLength(1);
    expect(writes()).toEqual([['POST', SUBMIT]]);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('keeps viewing a dataset read-only until the user explicitly submits cataloging', async () => {
  mount();
  await screen.findByRole('button', { name: '生成编目建议' });
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(writes()).toHaveLength(0);
  expect(jobReads()).toBe(0);
});

it('does not show a receipt that arrives after the user changes to another dataset', async () => {
  const pending = deferred<Receipt>(); delayed = pending;
  mount(); await submit();
  fireEvent.click(screen.getByRole('link', { name: '另一张合成表' }));
  await screen.findByRole('heading', { name: 'raw.returns' });
  await resolveReceipt(pending);
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(screen.queryByText('编目任务已提交', { exact: true })).toBeNull();
  expect(screen.getByTestId('handoff-route').textContent).toBe('/datasets/' + OTHER);
  expect(jobReads()).toBe(0);
  expect(writes()).toEqual([['POST', SUBMIT]]);
});

it.each(['tenant', 'user', 'manage feature'] as const)('discards a delayed accepted receipt after the %s changes', async identity => {
  const pending = deferred<Receipt>(); delayed = pending;
  mount(); await submit();
  if (identity === 'tenant') me = { ...member(), tenant: { id: 'other-handoff-tenant', name: '另一合成机构' } };
  else if (identity === 'user') me = { ...member(), user: { ...member().user, id: 'other-handoff-user' } };
  else me = { ...member(), features: ['df.catalog.view'] };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成身份' }));
  await waitFor(() => expect(screen.getByTestId('handoff-user').textContent).toBe(me.tenant.id + '/' + me.user.id + '/' + me.features.join(',')));
  await resolveReceipt(pending);
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(screen.queryByText('编目任务已提交', { exact: true })).toBeNull();
  expect(jobReads()).toBe(0);
  expect(writes()).toEqual([['POST', SUBMIT]]);
});

it('keeps an accepted receipt visible without automatically opening or resubmitting the job', async () => {
  mount(); await submit();
  const track = await screen.findByRole('link', { name: TRACK });
  expect(track.getAttribute('href')).toBe('/tasks?job=' + JOB);
  expect(screen.getByTestId('handoff-route').textContent).toBe('/datasets/' + DATASET);
  expect(jobReads()).toBe(0);
  expect(writes()).toEqual([['POST', SUBMIT]]);
});

it('does not invent a tracking route for a response without a valid job UUID', async () => {
  receipt = { job_id: 'accepted-without-a-valid-uuid' };
  mount(); await submit();
  await screen.findByText('编目回执缺少有效任务编号，请在任务中心核对，请勿重复提交。', { exact: true });
  expect(screen.queryByText('编目任务已提交', { exact: true })).toBeNull();
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(jobReads()).toBe(0);
});

it('opens the completed task review route only from the actual matching visible result link', async () => {
  current = job({ id: JOB.toUpperCase(), status: 'done', result_link: '/app/datasets/' + DATASET });
  mount('/tasks?job=' + JOB); await openedTask();
  const review = await screen.findByRole('link', { name: REVIEW });
  expect(review.getAttribute('href')).toBe('/catalog/suggestions?dataset_id=' + DATASET);
  expect(screen.getByRole('link', { name: '查看目标对象' }).getAttribute('href')).toBe('/datasets/' + DATASET);
  expect(writes()).toHaveLength(0);
  fireEvent.click(review);
  await screen.findByRole('checkbox', { name: '选择建议 ' + SUGGESTION });
  expect(screen.getByTestId('handoff-route').textContent).toBe('/catalog/suggestions?dataset_id=' + DATASET);
  expect(writes()).toHaveLength(0);
});

it.each(['pending', 'running', 'failed', 'canceled'] satisfies Job['status'][])('does not offer pending suggestions for a %s task', async status => {
  current = job({ status, result_link: '/app/datasets/' + DATASET });
  mount('/tasks?job=' + JOB); await openedTask();
  expect(screen.queryByRole('link', { name: REVIEW })).toBeNull();
  expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === SCOPE)).toBe(false);
  expect(writes()).toHaveLength(0);
});

it.each([
  ['another job id', { id: '00000000-0000-4000-8000-000000000411' }],
  ['another job kind', { kind: 'export_run' }],
  ['another target kind', { target: { type: 'source', id: DATASET } }],
  ['missing target', { target: { type: 'dataset', id: null } }],
  ['no returned result link', { result_link: null }],
  ['another dataset result', { result_link: '/app/datasets/' + OTHER }],
  ['a task result instead of a dataset', { result_link: '/app/tasks?job=' + JOB }],
] satisfies [string, Partial<Job>][])('does not infer catalog visibility from %s', async (_name, patch) => {
  current = job({ status: 'done', result_link: '/app/datasets/' + DATASET, ...patch });
  mount('/tasks?job=' + JOB); await openedTask();
  expect(screen.queryByRole('link', { name: REVIEW })).toBeNull();
  expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === SCOPE)).toBe(false);
  expect(writes()).toHaveLength(0);
});

it.each([
  ['catalog feature', ['df.dataset.manage']],
  ['management feature', ['df.catalog.view']],
] satisfies [string, string[]][])('keeps the review shortcut absent without the current %s', async (_name, features) => {
  me = { ...member(), features };
  current = job({ status: 'done', result_link: '/app/datasets/' + DATASET });
  mount('/tasks?job=' + JOB); await openedTask();
  expect(screen.queryByRole('link', { name: REVIEW })).toBeNull();
  expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === SCOPE)).toBe(false);
  expect(writes()).toHaveLength(0);
});
