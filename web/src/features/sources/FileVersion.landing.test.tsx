import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, RouterProvider, Routes, useLocation } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import { createAppRouter } from '../../app/router';
import { SessionProvider, useSession } from '../../app/session';
import type { Me } from '../../app/session';
import { FileVersion } from './FileVersion';
import type { Source } from './types';

type FileResponse = components['schemas']['FileVersionResponse'];
type JobResponse = components['schemas']['JobResponse'];
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));

const VERSION = '00000000-0000-4000-8000-000000000501';
const OTHER = '00000000-0000-4000-8000-000000000502';
const SOURCE = '00000000-0000-4000-8000-000000000503';
const JOB = '00000000-0000-4000-8000-000000000504';
const LAND = '/file-versions/' + VERSION + '/land';

function member(): Me {
  return {
    user: { id: '00000000-0000-4000-8000-000000000510', name: '合成成员', email: 'landing@example.invalid', identity: 'member' },
    tenant: { id: '00000000-0000-4000-8000-000000000511', name: '合成机构' },
    features: ['df.source.manage'],
    deployment: { mode: 'single', tier: 1, worker: true, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function source(): Source {
  return {
    id: SOURCE, key: 'synthetic_file', name: '合成文件源', type: 'file', description: '',
    config: {}, config_redacted: false, credentials: {}, allow_actions: false,
    max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null, config_version_tested: 1, needs_retest: false },
    discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: null, truncated: false },
    config_version: 1, owner: { id: '00000000-0000-4000-8000-000000000512', name: '合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}
function file(id = VERSION): FileResponse {
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'synthetic.xlsx' : 'other-synthetic.xlsx',
    size_bytes: 100, sha256: '0'.repeat(64), format: 'xlsx', encoding: '',
    encoding_confidence: null, options: {}, status: 'ready', error_code: '', error_details: null,
    job_id: '00000000-0000-4000-8000-000000000513', original_deleted_at: null, created_at: '2026-12-24T00:00:00Z',
    parsed_at: '2026-12-24T00:00:01Z',
    sheets: [
      { name: 'Sales', hidden: false, selected: true, rows: 2, cols: 1, columns: [{ name: 'amount', logical_type: 'decimal(7,3)' }] },
      { name: 'Returns', hidden: false, selected: true, rows: 1, cols: 1, columns: [{ name: 'code', type: 'string' }] },
    ],
  };
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
let me: Me;
let versions: Record<string, FileResponse>;
let currentSource: Source;
let holdNext: boolean;
let held: ReturnType<typeof deferred<FileResponse>> | null;
let holdPost: ReturnType<typeof deferred<JobResponse>> | null;
let postError: ApiError | null;
let unexpected: string[];

function writes(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
function fileReads(): string[] {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/file-versions/')).map(([, path]) => path);
}
beforeEach(() => {
  me = member(); versions = { [VERSION]: file(), [OTHER]: file(OTHER) }; currentSource = source();
  holdNext = false; held = null; holdPost = null; postError = null; unexpected = [];
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET') {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/sources/' + SOURCE) return structuredClone(currentSource);
      const match = /^\/file-versions\/([0-9a-f-]+)$/.exec(path);
      const value = match?.[1] ? versions[match[1]] : undefined;
      if (value) {
        if (holdNext) { holdNext = false; held = deferred<FileResponse>(); return held.promise; }
        return structuredClone(value);
      }
    }
    if (method === 'POST' && (path === LAND || path === '/file-versions/' + OTHER + '/land')) {
      if (postError) throw postError;
      if (holdPost) return holdPost.promise;
      return { job_id: JOB } satisfies JobResponse;
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Unexpected request outside this synthetic file-landing scenario');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(writes().every(([method, path]) => method === 'POST' && (
    path === LAND || path === '/file-versions/' + OTHER + '/land'
  ))).toBe(true);
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const location = useLocation();
  const { refresh } = useSession();
  return <>
    <output data-testid="landing-route">{location.pathname + location.search}</output>
    <Link to={'/file-versions/' + OTHER}>另一文件版本</Link>
    <Link to={'/file-versions/' + VERSION}>原文件版本</Link>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(): void {
  render(<SessionProvider><MemoryRouter initialEntries={['/file-versions/' + VERSION]}>
    <Tools /><Routes><Route path="/file-versions/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter></SessionProvider>);
}
async function ready(id = VERSION): Promise<void> {
  await screen.findByText(versions[id]?.file_name ?? 'missing synthetic filename', { exact: true });
  await waitFor(() => expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === '/sources/' + SOURCE)).toBe(true));
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}
function sheet(name: string): HTMLElement {
  const row = screen.getByText(name, { exact: true }).closest('li, .ant-list-item');
  if (!(row instanceof HTMLElement)) throw new Error('Returned synthetic sheet row was not rendered');
  return row;
}
async function choose(name: string, target?: string): Promise<void> {
  const checkbox = within(sheet(name)).getByRole('checkbox', { name: '选择落地' });
  await waitFor(() => expect((checkbox as HTMLInputElement).disabled).toBe(false));
  fireEvent.click(checkbox);
  if (target !== undefined) fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 ' + name }), { target: { value: target } });
}
function previewButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: '预览落地' }) as HTMLButtonElement;
}
async function preview(): Promise<HTMLElement> {
  fireEvent.click(previewButton());
  return await screen.findByRole('dialog', { name: '确认工作表落地' });
}
function confirm(dialog: HTMLElement): void {
  fireEvent.click(within(dialog).getByRole('button', { name: '确认提交' }));
}
function noEnabledLanding(): void {
  const buttons = screen.queryAllByRole('button', { name: /^(预览落地|确认落地|确认提交)$/ });
  expect(buttons.every(button => (button as HTMLButtonElement).disabled)).toBe(true);
  expect(writes()).toHaveLength(0);
}

it('previews every chosen mapping through the production route and submits once only after explicit confirmation', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    await choose('Returns', 'returns'); await choose('Sales', 'orders');
    const dialog = await preview();
    const mapping = within(dialog).getByRole('list', { name: '工作表落地映射' });
    expect(within(mapping).getAllByRole('listitem').map(item => item.textContent)).toEqual([
      'Sales → raw.orders', 'Returns → raw.returns',
    ]);
    expect(writes()).toHaveLength(0);
    confirm(dialog);
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0]).toEqual(['POST', LAND, { body: {
      sheets: [{ name: 'Sales', table_name: 'orders' }, { name: 'Returns', table_name: 'returns' }], write_mode: 'replace',
    } }]);
    await screen.findByText(/已提交落地任务/);
    expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
    expect(screen.queryByText('落地已完成', { exact: true })).toBeNull();
    expect(writes()).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('does not silently omit a checked sheet whose logical name is still empty', async () => {
  mount(); await ready(); await choose('Sales', 'orders'); await choose('Returns');
  expect(screen.getAllByRole('checkbox', { name: '选择落地' }).filter(box => (box as HTMLInputElement).checked)).toHaveLength(2);
  // Exercise the action actually present in either generation of the same page.
  const primary = screen.getByRole('button', { name: /^(预览落地|确认落地)$/ }) as HTMLButtonElement;
  fireEvent.click(primary);
  expect(writes()).toHaveLength(0);
  expect(primary.disabled).toBe(true);
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 Returns' }), { target: { value: 'returns' } });
  expect(previewButton().disabled).toBe(false);
  const dialog = await preview();
  expect(within(dialog).getByText('Returns → raw.returns', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0);
});

it.each([
  ['uppercase', 'Orders'], ['punctuation', 'order-items'], ['reserved prefix', 'df_orders'],
  ['over 63 characters', 'a'.repeat(64)], ['surrounding spaces', ' orders '],
] as const)(
  'keeps the returned sheet selected but refuses the invalid target name with %s',
  async (_label, target) => {
    mount(); await ready(); await choose('Sales', target);
    expect((screen.getByRole('textbox', { name: '逻辑表名 Sales' }) as HTMLInputElement).value).toBe(target);
    expect(previewButton().disabled).toBe(true);
    expect(writes()).toHaveLength(0);
  },
);

it('refuses two selected sheets mapped to the same logical name', async () => {
  mount(); await ready(); await choose('Sales', 'orders'); await choose('Returns', 'orders');
  expect(previewButton().disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('refuses twenty-one selected mappings instead of truncating the visible selection', async () => {
  versions[VERSION] = { ...file(), sheets: Array.from({ length: 21 }, (_, index) => ({
    name: 'Sheet' + String(index + 1), selected: true, rows: 1, cols: 1, columns: [{ name: 'value', type: 'string' }],
  })) };
  mount(); await ready();
  for (let index = 1; index <= 21; index += 1) await choose('Sheet' + String(index), 'table_' + String(index));
  expect(screen.getAllByRole('checkbox', { name: '选择落地' }).filter(control => (control as HTMLInputElement).checked)).toHaveLength(21);
  expect(previewButton().disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('cancels a complete preview without sending a landing request', async () => {
  mount(); await ready(); await choose('Sales', 'orders');
  const dialog = await preview();
  fireEvent.click(within(dialog).getByRole('button', { name: /^返\s*回$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull());
  expect(writes()).toHaveLength(0);
});

it('previews the newly edited complete selection rather than replaying a cancelled mapping', async () => {
  mount(); await ready(); await choose('Sales', 'orders');
  const old = await preview();
  fireEvent.click(within(old).getByRole('button', { name: /^返\s*回$/ }));
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 Sales' }), { target: { value: 'orders_checked' } });
  const current = await preview();
  expect(within(current).getByText('Sales → raw.orders_checked', { exact: true })).toBeTruthy();
  expect(within(current).queryByText('Sales → raw.orders', { exact: true })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it('closes and freezes an old confirmation during a same-path delayed metadata refresh', async () => {
  mount(); await ready(); await choose('Sales', 'orders');
  const open = await preview();
  expect(fileReads()).toEqual(['/file-versions/' + VERSION]);
  expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/sources/' + SOURCE)).toHaveLength(1);
  holdNext = true;
  fireEvent.click(within(open).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(held).not.toBeNull());
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(fileReads()).toEqual(['/file-versions/' + VERSION, '/file-versions/' + VERSION]);
  noEnabledLanding();
  const pending = held;
  if (!pending) throw new Error('Expected an owned delayed synthetic metadata response');
  await act(async () => { pending.resolve(file()); await pending.promise; });
  await ready();
  expect(fileReads()).toEqual(['/file-versions/' + VERSION, '/file-versions/' + VERSION]);
  expect(writes()).toHaveLength(0);
  const current = await preview();
  expect(within(current).getByText('Sales → raw.orders', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0);
});

it('refuses the entire old selection when a selected sheet disappears in the refreshed metadata', async () => {
  mount(); await ready(); await choose('Sales', 'orders'); await choose('Returns', 'returns');
  const open = await preview(); holdNext = true;
  fireEvent.click(within(open).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(held).not.toBeNull());
  noEnabledLanding();
  const pending = held;
  if (!pending) throw new Error('Missing delayed synthetic refresh');
  const refreshed = { ...file(), sheets: file().sheets.slice(0, 1) };
  versions[VERSION] = refreshed;
  await act(async () => { pending.resolve(structuredClone(refreshed)); await pending.promise; });
  await screen.findByText('所选工作表已不在当前版本中，请重新核对全部选择。', { exact: true });
  expect(previewButton().disabled).toBe(true);
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: '清除全部选择' }));
  await choose('Sales', 'orders');
  const current = await preview();
  expect(within(within(current).getByRole('list', { name: '工作表落地映射' })).getAllByRole('listitem')).toHaveLength(1);
  expect(within(current).getByText('Sales → raw.orders', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0);
});

it('keeps submission frozen after a failed refresh instead of restoring an old confirmation', async () => {
  mount(); await ready(); await choose('Sales', 'orders'); const open = await preview(); holdNext = true;
  fireEvent.click(within(open).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(held).not.toBeNull());
  const pending = held;
  if (!pending) throw new Error('Missing delayed synthetic refresh');
  await act(async () => { pending.reject(new ApiError({ status: 503, code: 'service_unavailable', message: '合成刷新暂不可用' })); await pending.promise.catch(() => undefined); });
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  noEnabledLanding();
});

it('does not carry a selection to another file version or replay it on return', async () => {
  mount(); await ready(); await choose('Sales', 'orders');
  fireEvent.click(screen.getByRole('link', { name: '另一文件版本' }));
  await ready(OTHER);
  expect(screen.getAllByRole('checkbox', { name: '选择落地' }).every(control => !(control as HTMLInputElement).checked)).toBe(true);
  expect(screen.queryByRole('textbox', { name: '逻辑表名 Sales' })).toBeNull();
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  fireEvent.click(screen.getByRole('link', { name: '原文件版本' })); await ready();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 Sales' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it.each(['user', 'tenant'] as const)('clears the pending selection after the current %s changes', async identity => {
  mount(); await ready(); await choose('Sales', 'orders');
  me = identity === 'user'
    ? { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000514' } }
    : { ...me, tenant: { ...me.tenant, id: '00000000-0000-4000-8000-000000000515' } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/me')).toHaveLength(2));
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  await ready();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 Sales' })).toBeNull();
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

const unavailable: [string, () => void][] = [
  ['tier 2', () => { me = { ...me, deployment: { ...me.deployment, tier: 2 } }; }],
  ['tier 3', () => { me = { ...me, deployment: { ...me.deployment, tier: 3 } }; }],
  ['worker unavailable', () => { me = { ...me, deployment: { ...me.deployment, worker: false } }; }],
  ['source-management feature absent', () => { me = { ...me, features: [] }; }],
  ['returned source not manageable', () => { currentSource = { ...currentSource, my_actions: ['discover'] }; }],
  ['source response belongs to another source', () => { currentSource = { ...currentSource, id: '00000000-0000-4000-8000-000000000599' }; }],
  ['file not ready', () => { versions[VERSION] = { ...file(), status: 'failed' }; }],
  ['original file removed', () => { versions[VERSION] = { ...file(), original_deleted_at: '2026-12-25T00:00:00Z' }; }],
  ['tenant identity absent', () => { me = { ...me, tenant: { ...me.tenant, id: '' } }; }],
  ['user identity absent', () => { me = { ...me, user: { ...me.user, id: '' } }; }],
];
it.each(unavailable)('does not enable landing when %s, while preserving the returned read-only preview', async (_name, change) => {
  change(); mount(); await ready();
  expect(screen.getByText('amount · decimal(7,3)', { exact: true })).toBeTruthy();
  expect(screen.getByRole('link', { name: '返回数据源' }).getAttribute('href')).toBe('/sources/' + SOURCE);
  for (const checkbox of screen.queryAllByRole('checkbox', { name: '选择落地' })) {
    expect((checkbox as HTMLInputElement).disabled).toBe(true);
  }
  noEnabledLanding();
});

it('does not enable landing when the returned file identity does not match the route', async () => {
  versions[VERSION] = { ...file(), id: OTHER };
  mount();
  await screen.findByText('文件版本与当前地址不一致，请刷新核对。', { exact: true });
  expect(fileReads()).toEqual(['/file-versions/' + VERSION]);
  expect(screen.queryByText('synthetic.xlsx', { exact: true })).toBeNull();
  expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === '/sources/' + SOURCE)).toBe(false);
  noEnabledLanding();
});

it('keeps an unparsed returned sheet read-only without inventing selectable column metadata', async () => {
  versions[VERSION] = { ...file(), sheets: [{ name: 'Notes', hidden: true, selected: false }] };
  mount(); await ready();
  expect(screen.getByText('Notes', { exact: true })).toBeTruthy();
  expect(screen.getByText('隐藏工作表', { exact: true })).toBeTruthy();
  expect(screen.queryByRole('checkbox', { name: '选择落地' })).toBeNull();
  noEnabledLanding();
});

it('does not describe a rejected occupied target as overwrite success or automatically retry it', async () => {
  postError = new ApiError({ status: 409, code: 'dataset_name_taken', message: '合成目标名已存在' });
  mount(); await ready(); await choose('Sales', 'orders');
  const dialog = await preview(); confirm(dialog);
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText('dataset_name_taken', { exact: true });
  expect(screen.queryByText(/已提交落地任务/)).toBeNull();
  expect(screen.queryByText('覆盖完成', { exact: true })).toBeNull();
  expect(screen.queryByText('落地已完成', { exact: true })).toBeNull();
  expect(writes()).toHaveLength(1);
});

it('ignores a previous version acceptance after navigation without submitting the new version', async () => {
  holdPost = deferred<JobResponse>();
  mount(); await ready(); await choose('Sales', 'orders');
  const dialog = await preview(); confirm(dialog);
  await waitFor(() => expect(writes()).toHaveLength(1));
  fireEvent.click(screen.getByRole('link', { name: '另一文件版本' })); await ready(OTHER);
  const response = holdPost;
  if (!response) throw new Error('Missing owned delayed synthetic acceptance');
  await act(async () => { response.resolve({ job_id: JOB }); await response.promise; });
  expect(screen.queryByText(new RegExp(JOB))).toBeNull();
  expect(screen.queryByText(/已提交落地任务/)).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 Sales' })).toBeNull();
  expect(writes()).toHaveLength(1);
  expect(fileReads()).toContain('/file-versions/' + OTHER);
});

it('confirms exactly the returned single CSV mapping without putting raw in the request', async () => {
  versions[VERSION] = { ...file(), format: 'csv', file_name: 'synthetic.csv', encoding: 'utf-8',
    sheets: [{ name: 'CSV', selected: true, hidden: false, rows: 2, cols: 1, columns: [{ name: 'amount', type: 'integer' }] }] };
  mount(); await ready(); await choose('CSV', 'ledger');
  const dialog = await preview();
  expect(within(dialog).getByText('CSV → raw.ledger', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0); confirm(dialog);
  await screen.findByText(/已提交落地任务/);
  expect(writes()).toEqual([['POST', LAND, { body: { sheets: [{ name: 'CSV', table_name: 'ledger' }], write_mode: 'replace' } }]]);
});

it('keeps contradictory parse metadata read-only rather than inferring a parsed sheet', async () => {
  versions[VERSION] = { ...file(), sheets: [
    { name: 'NotSelected', selected: false, hidden: true, columns: [{ name: 'value' }] },
    { name: 'NoColumns', selected: true, hidden: false },
    { name: 'BadColumns', selected: true, hidden: false, columns: [{ type: 'string' }] },
  ] };
  mount(); await ready();
  for (const name of ['NotSelected', 'NoColumns', 'BadColumns']) {
    expect(within(sheet(name)).queryByRole('checkbox', { name: '选择落地' })).toBeNull();
  }
  noEnabledLanding();
});

it('keeps an untrackable acceptance from being treated as a completed job or submitted again', async () => {
  holdPost = deferred<JobResponse>();
  mount(); await ready(); await choose('Sales', 'orders');
  confirm(await preview());
  await waitFor(() => expect(writes()).toHaveLength(1));
  const response = holdPost;
  if (!response) throw new Error('Expected a pending synthetic receipt');
  await act(async () => { response.resolve({ job_id: 'untrackable-receipt' }); await response.promise; });
  await screen.findByText('提交回执缺少有效任务编号，请在任务中心核对，请勿重复提交。', { exact: true });
  await ready();
  expect(screen.queryByText(/已提交落地任务/)).toBeNull();
  expect(screen.queryByText('落地已完成', { exact: true })).toBeNull();
  const next = screen.queryByRole('button', { name: '预览落地' }) as HTMLButtonElement | null;
  if (next) { expect(next.disabled).toBe(true); fireEvent.click(next); }
  expect(writes()).toHaveLength(1);
});
