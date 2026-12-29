import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useEffect } from 'react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, RouterProvider, Routes, useNavigate } from 'react-router';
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
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));

const VERSION = '00000000-0000-4000-8000-000000000901';
const OTHER = '00000000-0000-4000-8000-000000000902';
const SOURCE = '00000000-0000-4000-8000-000000000903';
const USER = '00000000-0000-4000-8000-000000000910';
const TENANT = '00000000-0000-4000-8000-000000000911';
const WARNING = /^正文中有 .* 个单元格已截短（每格最多 32,767 字符）$/;
const warning = (count: number): string => '正文中有 ' + count + ' 个单元格已截短（每格最多 32,767 字符）';

function member(): Me {
  return {
    user: { id: USER, name: '合成成员', email: 'clip@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '合成机构' }, features: ['df.source.manage'],
    deployment: { mode: 'single', tier: 1, worker: true, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function source(): Source {
  return {
    id: SOURCE, key: 'synthetic_clip', name: '合成文件源', type: 'file', description: '',
    config: {}, config_redacted: false, credentials: {}, allow_actions: false,
    max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null, config_version_tested: 1, needs_retest: false },
    discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: null, truncated: false },
    config_version: 1, owner: { id: USER, name: '合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}
// Only returned structure/count metadata. No cell text, original length or sample.
function sheet(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return { name: 'CSV', hidden: false, selected: true, rows: 2, cols: 2,
    columns: [{ name: 'code', type: 'string' }, { name: 'note', type: 'string' }],
    truncated_cells: 3, ...overrides };
}
function file(id = VERSION, overrides: Partial<FileResponse> = {}): FileResponse {
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'clip-synthetic.csv' : 'other-clip-synthetic.csv',
    size_bytes: 200_012, sha256: '0'.repeat(64), format: 'csv', encoding: 'utf-8', encoding_confidence: 1,
    options: { encoding: null, delimiter: 'auto', skip_rows: 7, header: false, format_hint: null, sheets: [] },
    status: 'ready', error_code: '', error_details: null,
    job_id: '00000000-0000-4000-8000-000000000904', original_deleted_at: null,
    created_at: '2026-12-24T00:00:00Z', parsed_at: '2026-12-24T00:00:01Z',
    sheets: [sheet()], ...overrides,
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
let nextFile: ReturnType<typeof deferred<FileResponse>> | null;
let nextSource: ReturnType<typeof deferred<Source>> | null;
let unexpected: string[];
let navigateTo: ((path: string) => void) | null;
let refreshSession: (() => Promise<void>) | null;
function fileReads(): string[] {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/file-versions/')).map(([, path]) => path);
}
async function settle(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

beforeEach(() => {
  me = member(); versions = { [VERSION]: file(), [OTHER]: file(OTHER) }; currentSource = source();
  nextFile = null; nextSource = null; unexpected = []; navigateTo = null; refreshSession = null;
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET') {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/sources/' + SOURCE) {
        if (nextSource) { const pending = nextSource; nextSource = null; return pending.promise; }
        return structuredClone(currentSource);
      }
      if (path === '/file-versions/' + VERSION || path === '/file-versions/' + OTHER) {
        if (nextFile) { const pending = nextFile; nextFile = null; return pending.promise; }
        const id = path === '/file-versions/' + VERSION ? VERSION : OTHER;
        return structuredClone(versions[id]);
      }
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Unexpected request outside the GET-only synthetic truncation metadata scenario');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.request.mock.calls.every(([method]) => method === 'GET')).toBe(true);
  vi.unstubAllGlobals();
});

function Tools(): ReactElement {
  const navigate = useNavigate();
  const { refresh } = useSession();
  useEffect(() => {
    navigateTo = path => { void navigate(path); }; refreshSession = refresh;
    return () => { navigateTo = null; refreshSession = null; };
  }, [navigate, refresh]);
  return <output>合成截短元数据路由</output>;
}
function mount(): void {
  render(<SessionProvider><MemoryRouter initialEntries={['/file-versions/' + VERSION]}>
    <Tools /><Routes><Route path="/file-versions/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter></SessionProvider>);
}
async function ready(id = VERSION): Promise<void> {
  await screen.findByText(versions[id]?.file_name ?? 'missing synthetic filename', { exact: true });
  await waitFor(() => expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === '/sources/' + SOURCE)).toBe(true));
  await settle();
}
function noWarning(): void {
  expect(screen.queryByText(WARNING)).toBeNull();
  expect(screen.queryByText(warning(0), { exact: true })).toBeNull();
}
function refreshFile(): void {
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
}
async function changeVersion(id: string): Promise<void> {
  const navigate = navigateTo;
  if (!navigate) throw new Error('Missing the normal route harness');
  await act(async () => { navigate('/file-versions/' + id); });
}

it('shows the current positive count through the production guarded route for an authorized read-only viewer', async () => {
  currentSource.my_actions = ['discover'];
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    const message = screen.getByText(warning(3), { exact: true });
    const alert = message.closest('[role="alert"]');
    expect(alert).toBeInstanceOf(HTMLElement);
    expect(within(alert as HTMLElement).getByText(warning(3), { exact: true })).toBeTruthy();
    expect(screen.getByText('编码：utf-8', { exact: true })).toBeTruthy();
    expect(screen.getByText('2 行', { exact: true })).toBeTruthy();
    expect(screen.getByText('2 列', { exact: true })).toBeTruthy();
    expect(screen.queryByRole('checkbox', { name: '选择落地' })).toBeNull();
    expect(screen.queryByRole('button', { name: '修改解析选项' })).toBeNull();
    expect(fileReads()).toEqual(['/file-versions/' + VERSION]);
    expect(fake.request.mock.calls.filter(([, path]) => path === '/sources/' + SOURCE)).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('does not add a management, worker or tier-one requirement to an already authorized metadata read', async () => {
  currentSource.my_actions = ['discover'];
  me.features = []; me.deployment.tier = 2; me.deployment.worker = false;
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  expect(screen.queryByRole('checkbox', { name: '选择落地' })).toBeNull();
});

it('accepts a positive count equal to the returned sheet cell total without accumulating it', async () => {
  versions[VERSION] = file(VERSION, { sheets: [sheet({ truncated_cells: 4 })] });
  mount(); await ready();
  expect(screen.getAllByText(warning(4), { exact: true })).toHaveLength(1);
});

it('keeps a historical sheet with no count readable without inventing zero', async () => {
  const legacy = sheet(); delete legacy.truncated_cells;
  versions[VERSION] = file(VERSION, { sheets: [legacy] });
  mount(); await ready();
  expect(screen.getByText('code · string', { exact: true })).toBeTruthy();
  noWarning();
});

const invalidCounts: [string, unknown][] = [
  ['zero', 0], ['negative', -1], ['fraction', 1.25], ['numeric text', '3'],
  ['null', null], ['boolean', true], ['object', {}], ['array', []],
  ['unsafe integer', 9007199254740992], ['larger than the sheet cell total', 5],
];
it.each(invalidCounts)('omits an invalid count: %s', async (_name, count) => {
  versions[VERSION] = file(VERSION, { sheets: [sheet({ truncated_cells: count })] });
  mount(); await ready(); noWarning();
});

const incompleteSheets: [string, Record<string, unknown>][] = [
  ['non-CSV sheet name', { name: 'Other' }],
  ['hidden sheet', { hidden: true }],
  ['missing hidden flag', { hidden: undefined }],
  ['unselected sheet', { selected: false }],
  ['missing selected flag', { selected: undefined }],
  ['missing row count', { rows: undefined }],
  ['negative row count', { rows: -1 }],
  ['fractional row count', { rows: 1.5 }],
  ['boolean row count', { rows: true }],
  ['text row count', { rows: '2' }],
  ['zero columns', { cols: 0, columns: [] }],
  ['missing column count', { cols: undefined }],
  ['fractional column count', { cols: 1.5 }],
  ['boolean column count', { cols: true }],
  ['column array length mismatch', { cols: 1 }],
  ['missing column name', { columns: [{ type: 'string' }, { name: 'day', type: 'date' }] }],
  ['blank column name', { columns: [{ name: ' ', type: 'string' }, { name: 'day', type: 'date' }] }],
  ['missing parsed columns', { columns: undefined }],
];
it.each(incompleteSheets)('does not report a count for incomplete parsed metadata: %s', async (_name, changes) => {
  const value = sheet(changes);
  for (const key of Object.keys(value)) if (value[key] === undefined) delete value[key];
  versions[VERSION] = file(VERSION, { sheets: [value] });
  mount(); await ready(); noWarning();
});

it.each([
  ['no sheets', []],
  ['more than one sheet', [sheet(), sheet({ name: 'Other' })]],
] satisfies [string, Record<string, unknown>[]][])('does not merge or guess counts with %s', async (_name, sheets) => {
  versions[VERSION] = file(VERSION, { sheets });
  mount(); await ready(); noWarning();
});

it.each(['uploaded', 'pending', 'parsing', 'landing', 'failed'])('does not present a non-ready %s preview as a completed count', async status => {
  versions[VERSION] = file(VERSION, { status });
  mount(); await ready(); noWarning();
});

it.each(['xlsx', null])('does not treat format %s as a ready CSV count', async format => {
  versions[VERSION] = file(VERSION, { format });
  mount(); await ready(); noWarning();
});

it('does not attach a count returned for another file version to the current route', async () => {
  versions[VERSION] = file(OTHER);
  mount();
  await waitFor(() => expect(fileReads()).toEqual(['/file-versions/' + VERSION]));
  await settle(); noWarning();
  expect(screen.queryByText('other-clip-synthetic.csv', { exact: true })).toBeNull();
});

it.each([
  ['different source id', { id: OTHER }],
  ['non-file source', { type: 'postgresql' }],
] satisfies [string, Partial<Source>][])('does not attach CSV metadata to a %s', async (_name, changes) => {
  currentSource = { ...source(), ...changes };
  mount(); await ready(); noWarning();
});

it.each(['user', 'tenant'] as const)('does not reuse a count when the current %s identity is incomplete', async kind => {
  if (kind === 'user') me.user = { ...me.user, id: 'legacy-user' };
  else me.tenant = { ...me.tenant, id: 'legacy-tenant' };
  mount(); await ready(); noWarning();
});

it('does not show a count while the initial file metadata read is pending', async () => {
  const pending = deferred<FileResponse>(); nextFile = pending;
  mount();
  await waitFor(() => expect(fileReads()).toHaveLength(1));
  noWarning();
  await act(async () => { pending.resolve(file()); });
  await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
});

it('waits for the corresponding source metadata read before displaying the count', async () => {
  const pending = deferred<Source>(); nextSource = pending;
  mount(); await ready(); noWarning();
  await act(async () => { pending.resolve(source()); });
  expect(await screen.findByText(warning(3), { exact: true })).toBeTruthy();
});

it('hides the old count during a manual refresh and replaces it only with the fresh response', async () => {
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  const pending = deferred<FileResponse>(); nextFile = pending;
  refreshFile();
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  noWarning();
  const fresh = file(VERSION, { sheets: [sheet({ truncated_cells: 1 })] });
  await act(async () => { pending.resolve(fresh); });
  expect(await screen.findByText(warning(1), { exact: true })).toBeTruthy();
  expect(screen.queryByText(warning(3), { exact: true })).toBeNull();
  expect(screen.getAllByText(WARNING)).toHaveLength(1);
});

it('does not retain a previous positive count after a fresh historical response omits the field', async () => {
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  const legacy = sheet(); delete legacy.truncated_cells;
  versions[VERSION] = file(VERSION, { sheets: [legacy] });
  refreshFile();
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  await ready(); noWarning();
});

it('does not retain a previous count when the refresh returns a normal metadata read error', async () => {
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  const pending = deferred<FileResponse>(); nextFile = pending;
  refreshFile();
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  await act(async () => { pending.reject(new ApiError({ status: 503, code: 'service_unavailable', message: '合成元数据暂不可用' })); });
  expect(await screen.findByText('service_unavailable', { exact: true })).toBeTruthy();
  noWarning();
});

it('hides the old count in the real CSV option editor and restores the unchanged read only on cancel', async () => {
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  const edit = await screen.findByRole('button', { name: '修改解析选项' });
  await waitFor(() => expect((edit as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(edit);
  const dialog = await screen.findByRole('dialog', { name: '修改 CSV 解析选项' });
  noWarning();
  expect(fileReads()).toHaveLength(1);
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  expect(await screen.findByText(warning(3), { exact: true })).toBeTruthy();
  expect(fileReads()).toHaveLength(1);
});

it('does not revive a delayed other-version count after normal route navigation has returned', async () => {
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  const pending = deferred<FileResponse>(); nextFile = pending;
  await changeVersion(OTHER);
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  noWarning();
  versions[VERSION] = file(VERSION, { sheets: [sheet({ truncated_cells: 1 })] });
  await changeVersion(VERSION); await ready();
  expect(await screen.findByText(warning(1), { exact: true })).toBeTruthy();
  await act(async () => { pending.resolve(file(OTHER, { sheets: [sheet({ truncated_cells: 4 })] })); });
  expect(screen.getByText(warning(1), { exact: true })).toBeTruthy();
  expect(screen.queryByText(warning(4), { exact: true })).toBeNull();
});

it('clears the previous identity count until the normal new-session file read completes', async () => {
  mount(); await ready();
  expect(screen.getByText(warning(3), { exact: true })).toBeTruthy();
  const pending = deferred<FileResponse>(); nextFile = pending;
  me.user = { ...me.user, id: '00000000-0000-4000-8000-000000000919' };
  const refresh = refreshSession;
  if (!refresh) throw new Error('Missing the normal session refresh harness');
  await act(async () => { await refresh(); });
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  noWarning();
  await act(async () => { pending.resolve(file(VERSION, { sheets: [sheet({ truncated_cells: 1 })] })); });
  expect(await screen.findByText(warning(1), { exact: true })).toBeTruthy();
  expect(screen.queryByText(warning(3), { exact: true })).toBeNull();
});
