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
type Deferred<T> = { promise: Promise<T>; resolve: (value: T) => void; reject: (error: unknown) => void };
// Only owned normal response metadata and one explicit mocked land POST are used.
// No upload, real CSV, model, database, worker, or network is used by these UI cases.
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  upload: vi.fn<(path: string, body: FormData, signal?: AbortSignal) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request, uploadForm: fake.upload,
}));

const VERSION = '00000000-0000-4000-8000-000000000c01';
const OTHER = '00000000-0000-4000-8000-000000000c02';
const SOURCE = '00000000-0000-4000-8000-000000000c03';
const OTHER_SOURCE = '00000000-0000-4000-8000-000000000c04';
const PREVIEW_JOB = '00000000-0000-4000-8000-000000000c05';
const NEXT_PREVIEW_JOB = '00000000-0000-4000-8000-000000000c06';
const OTHER_PREVIEW_JOB = '00000000-0000-4000-8000-000000000c12';
const LAND_JOB = '00000000-0000-4000-8000-000000000c07';
const USER = '00000000-0000-4000-8000-000000000c08';
const TENANT = '00000000-0000-4000-8000-000000000c09';
const LAND = '/file-versions/' + VERSION + '/land';
const PICKER = '按文本落地的列';
const STALE = '文本校正选择已失效，请按当前预览重新选择列，或明确取消文本校正。';
const PREVIEW_CHANGED = '本次文本校正未受理：预览已变化。请刷新后重新选择列。';
const REFRESH_CHANGED = '刷新后重新选择文本列';
const UNCERTAIN = '未能确认落地是否受理，请在任务中心核对，请勿重复提交。';
const BAD_RECEIPT = '提交回执缺少有效任务编号，请在任务中心核对，请勿重复提交。';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function member(): Me {
  return {
    user: { id: USER, name: '文本落地合成成员', email: 'text-land@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '文本落地合成机构' }, features: ['df.source.manage'],
    deployment: { mode: 'single', tier: 1, worker: true, phase_features: [],
      lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 },
      web: { max_rows: 10000, timeout_seconds: 30 },
      export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function source(id = SOURCE): Source {
  return {
    id, key: id === SOURCE ? 'text_land' : 'other_text_land',
    name: id === SOURCE ? '文本落地合成源' : '另一文本落地合成源',
    type: 'file', description: '', config: {}, config_redacted: false, credentials: {},
    allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null,
      config_version_tested: 1, needs_retest: false },
    discovery: { status: 'stale', discovered_at: null, last_seq: null, truncated: false },
    config_version: 1, owner: { id: USER, name: '文本落地合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}
function columns(): Record<string, unknown>[] {
  return [
    { name: 'day', type: 'date', logical_type: 'date' },
    { name: 'code', type: 'integer', logical_type: 'integer' },
    { name: 'note', type: 'string', logical_type: 'string' },
  ];
}
function file(id = VERSION): FileResponse {
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'text-land.csv' : 'other-text-land.csv',
    size_bytes: 96, sha256: '0'.repeat(64), format: 'csv', encoding: 'utf-8',
    encoding_confidence: null,
    options: { encoding: 'utf-8', delimiter: ',', header: true, skip_rows: 0, format_hint: 'csv', sheets: [] },
    sheets: [{ name: 'CSV', hidden: false, selected: true, rows: 2, cols: 3, columns: columns() }],
    status: 'ready', error_code: '', error_details: null, job_id: id === VERSION ? PREVIEW_JOB : OTHER_PREVIEW_JOB,
    original_deleted_at: null, created_at: '2026-12-24T00:00:00Z', parsed_at: '2026-12-24T00:00:01Z',
  };
}
function withColumns(items: Record<string, unknown>[]): FileResponse {
  return { ...file(), sheets: [{ ...file().sheets[0], cols: items.length, columns: items }] };
}
function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
let me: Me;
let versions: Record<string, FileResponse>;
let sources: Record<string, Source>;
let postReceipt: unknown;
let postError: unknown;
let holdPost: Deferred<unknown> | null;
let holdNextFile: boolean;
let heldFile: Deferred<FileResponse> | null;
let unexpected: string[];

function writes(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
function fileReads(): string[] {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' &&
    path.startsWith('/file-versions/')).map(([, path]) => path);
}
function sourceReads(): string[] {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' &&
    path.startsWith('/sources/')).map(([, path]) => path);
}
function allowedGet(path: string): boolean {
  return path === '/me' || path === '/jobs?mine=true&status=running&limit=1'
    || path === '/notifications?unread=true&limit=1'
    || path === '/file-versions/' + VERSION || path === '/file-versions/' + OTHER
    || path === '/sources/' + SOURCE || path === '/sources/' + OTHER_SOURCE;
}
beforeEach(() => {
  me = member(); versions = { [VERSION]: file(), [OTHER]: file(OTHER) };
  sources = { [SOURCE]: source(), [OTHER_SOURCE]: source(OTHER_SOURCE) };
  postReceipt = { job_id: LAND_JOB }; postError = null; holdPost = null;
  holdNextFile = false; heldFile = null; unexpected = [];
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET' && allowedGet(path)) {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path.startsWith('/sources/')) return structuredClone(sources[path.slice('/sources/'.length)]);
      const value = versions[path.slice('/file-versions/'.length)];
      if (value) {
        if (holdNextFile) { holdNextFile = false; heldFile = deferred<FileResponse>(); return heldFile.promise; }
        return structuredClone(value);
      }
    }
    if (method === 'POST' && path === LAND) {
      if (postError !== null) throw postError;
      const receipt = holdPost ? await holdPost.promise : structuredClone(postReceipt);
      if (record(receipt) && typeof receipt.job_id === 'string' && UUID.test(receipt.job_id)
        && receipt.job_id !== PREVIEW_JOB) {
        // The normal original land receipt advances the same version's job, not its CSV bytes.
        versions[VERSION] = { ...file(), ...versions[VERSION], job_id: receipt.job_id };
      }
      return receipt;
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Request outside the fixed normal text-landing fixture');
  });
  fake.upload.mockReset().mockImplementation(async () => {
    throw new Error('This metadata-only UI fixture does not upload any file');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.request.mock.calls.every(([method, path]) =>
    method === 'GET' ? allowedGet(path) : method === 'POST' && path === LAND)).toBe(true);
  expect(fake.upload).not.toHaveBeenCalled();
  // The UI does not read jobs, data rows, additional previews, or any new endpoint.
  expect(fake.request.mock.calls.filter(([method, path]) =>
    method === 'GET' && /^\/jobs\//.test(path))).toHaveLength(0);
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const location = useLocation();
  const { refresh } = useSession();
  return <>
    <output data-testid="text-land-route">{location.pathname + location.search}</output>
    <Link to={'/file-versions/' + OTHER}>另一合成文件</Link>
    <Link to={'/file-versions/' + VERSION}>原合成文件</Link>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(): void {
  render(<SessionProvider><MemoryRouter initialEntries={['/file-versions/' + VERSION]}>
    <Tools /><Routes><Route path="/file-versions/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter></SessionProvider>);
}
async function ready(id = VERSION, sourceId = SOURCE): Promise<void> {
  await screen.findByText(versions[id]?.file_name ?? 'missing synthetic filename', { exact: true });
  await waitFor(() => expect(sourceReads()).toContain('/sources/' + sourceId));
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}
async function mapping(target = 'text_ledger'): Promise<void> {
  const checkbox = screen.getByRole('checkbox', { name: '选择落地' }) as HTMLInputElement;
  await waitFor(() => expect(checkbox.disabled).toBe(false));
  if (!checkbox.checked) fireEvent.click(checkbox);
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 CSV' }), { target: { value: target } });
}
async function textColumn(name = 'day'): Promise<HTMLSelectElement> {
  const picker = await screen.findByRole('combobox', { name: PICKER }) as HTMLSelectElement;
  await waitFor(() => expect(picker.disabled).toBe(false));
  fireEvent.change(picker, { target: { value: name } });
  return picker;
}
function previewButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: '预览落地' }) as HTMLButtonElement;
}
async function preview(): Promise<HTMLElement> {
  await waitFor(() => expect(previewButton().disabled).toBe(false));
  fireEvent.click(previewButton());
  return await screen.findByRole('dialog', { name: '确认工作表落地' });
}
function confirm(dialog: HTMLElement): void {
  fireEvent.click(within(dialog).getByRole('button', { name: '确认提交' }));
}
function expectedBody(column?: string, job = PREVIEW_JOB, target = 'text_ledger'): Record<string, unknown> {
  const base = { sheets: [{ name: 'CSV', table_name: target,
    ...(column ? { column_overrides: { [column]: { type: 'string' } } } : {}) }], write_mode: 'replace' };
  return column ? { ...base, expected_preview_job_id: job } : base;
}
function expectPost(index: number, column?: string, job = PREVIEW_JOB, target = 'text_ledger'): void {
  expect(writes()[index]).toEqual(['POST', LAND, { body: expectedBody(column, job, target) }]);
}
function expectNoCorrection(): void {
  const picker = screen.queryByRole('combobox', { name: PICKER }) as HTMLSelectElement | null;
  if (picker) expect(picker.disabled).toBe(true);
  expect(writes()).toHaveLength(0);
}
function expectLocked(count = 1): void {
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  for (const button of screen.queryAllByRole('button', { name: /^(预览落地|确认提交)$/ })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(button);
  }
  expect(writes()).toHaveLength(count);
}
async function refreshFromDialog(next: FileResponse): Promise<void> {
  const dialog = await preview();
  holdNextFile = true;
  fireEvent.click(within(dialog).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(heldFile).not.toBeNull());
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(writes()).toHaveLength(0);
  const held = heldFile;
  if (!held) throw new Error('Missing the owned delayed metadata response');
  versions[VERSION] = next;
  await act(async () => { held.resolve(structuredClone(next)); await held.promise; });
  await ready(VERSION, next.source_id);
}
function assertStale(count = 0): void {
  expect(screen.getByText(STALE, { exact: true })).toBeTruthy();
  expect(previewButton().disabled).toBe(true);
  fireEvent.click(previewButton());
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(writes()).toHaveLength(count);
}
function manualRefresh(): void {
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
}

it('uses the real app route and confirms date to text only for one returned column at the current preview job', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    expect(screen.getByText('day · date', { exact: true })).toBeTruthy();
    expect(screen.getByText('code · integer', { exact: true })).toBeTruthy();
    expect(screen.getByText('note · string', { exact: true })).toBeTruthy();
    expect(screen.queryByRole('combobox', { name: PICKER })).toBeNull();
    await mapping();
    const picker = await textColumn('day');
    expect(picker.multiple).toBe(false);
    expect(Array.from(picker.options).map(option => option.text)).toEqual([
      '不校正', 'day · date → 文本（string）', 'code · integer → 文本（string）',
    ]);
    expect(screen.queryByRole('textbox', { name: PICKER })).toBeNull();
    expect(fileReads()).toEqual(['/file-versions/' + VERSION]);
    expect(sourceReads()).toEqual(['/sources/' + SOURCE]);
    const dialog = await preview();
    expect(within(dialog).getByText('CSV → raw.text_ledger', { exact: true })).toBeTruthy();
    const changes = within(dialog).getByRole('list', { name: '列类型校正' });
    expect(within(changes).getAllByRole('listitem').map(row => row.textContent)).toEqual([
      'day · date → 文本（string）',
    ]);
    expect(within(dialog).getByText('仅提交以下完整清单；目标名已存在时将由服务端拒绝，不会覆盖已有数据。', { exact: true })).toBeTruthy();
    expect(writes()).toHaveLength(0);
    confirm(dialog);
    await screen.findByText('已提交落地任务，请在任务中心核对执行结果。', { exact: true });
    expect(writes()).toHaveLength(1); expectPost(0, 'day');
    await waitFor(() => expect(screen.getByRole('link', { name: '在任务中心查看落地进度' })
      .getAttribute('href')).toBe('/app/tasks?job=' + LAND_JOB));
    expect(fileReads()).toEqual(['/file-versions/' + VERSION, '/file-versions/' + VERSION]);
    expect(sourceReads()).toEqual(['/sources/' + SOURCE]);
    expect(screen.queryByText('落地已完成', { exact: true })).toBeNull();
    expectLocked();
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('keeps the old no-correction JSON byte-for-byte and never adds a preview condition', async () => {
  mount(); await ready(); await mapping();
  const dialog = await preview();
  expect(within(dialog).queryByRole('list', { name: '列类型校正' })).toBeNull();
  expect(writes()).toHaveLength(0); confirm(dialog);
  await waitFor(() => expect(writes()).toHaveLength(1));
  expectPost(0);
  expect(JSON.stringify(writes()[0]?.[2]?.body)).toBe(
    '{"sheets":[{"name":"CSV","table_name":"text_ledger"}],"write_mode":"replace"}',
  );
});

it('replaces a chosen text column rather than accumulating overrides', async () => {
  mount(); await ready(); await mapping(); await textColumn('day'); await textColumn('code');
  const dialog = await preview();
  const changes = within(dialog).getByRole('list', { name: '列类型校正' });
  expect(within(changes).getAllByRole('listitem').map(row => row.textContent)).toEqual([
    'code · integer → 文本（string）',
  ]);
  confirm(dialog); await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0, 'code');
});

it('requires explicit removal of a live correction before using the original unchanged POST', async () => {
  mount(); await ready(); await mapping(); const picker = await textColumn('day');
  fireEvent.change(picker, { target: { value: '' } });
  const dialog = await preview();
  expect(within(dialog).queryByRole('list', { name: '列类型校正' })).toBeNull();
  confirm(dialog); await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0);
});

it.each([
  ['integer', 'integer'], ['float', 'float'], ['boolean', 'boolean'],
  ['date', 'date'], ['timestamp', 'timestamp'], ['decimal', 'decimal(8,2)'],
] as const)('offers the actual returned %s descriptor without offering arbitrary destination types', async (kind, logical) => {
  versions[VERSION] = withColumns([{ name: 'returned_value', type: kind, logical_type: logical }]);
  mount(); await ready(); await mapping(); const picker = await textColumn('returned_value');
  expect(Array.from(picker.options).map(option => option.value)).toEqual(['', 'returned_value']);
  const dialog = await preview();
  expect(within(within(dialog).getByRole('list', { name: '列类型校正' }))
    .getByText('returned_value · ' + logical + ' → 文本（string）', { exact: true })).toBeTruthy();
  confirm(dialog); await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0, 'returned_value');
});

it('does not apply the table-only df_ prefix prohibition to an actual normalized column', async () => {
  versions[VERSION] = withColumns([{ name: 'df_day', type: 'date', logical_type: 'date' }]);
  mount(); await ready(); await mapping(); await textColumn('df_day');
  const dialog = await preview(); confirm(dialog);
  await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0, 'df_day');
});

it('does not offer a meaningless text-to-text correction for an all-string preview', async () => {
  versions[VERSION] = withColumns([{ name: 'note', type: 'string', logical_type: 'string' }]);
  mount(); await ready(); await mapping(); expectNoCorrection();
  const dialog = await preview(); confirm(dialog);
  await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0);
});

it('cancels the existing second confirmation without writing and previews the current edited table name', async () => {
  mount(); await ready(); await mapping(); await textColumn();
  const old = await preview();
  fireEvent.click(within(old).getByRole('button', { name: /^返\s*回$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull());
  expect(writes()).toHaveLength(0);
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 CSV' }), { target: { value: 'text_checked' } });
  const current = await preview();
  expect(within(current).getByText('CSV → raw.text_checked', { exact: true })).toBeTruthy();
  expect(within(current).queryByText('CSV → raw.text_ledger', { exact: true })).toBeNull();
  confirm(current); await waitFor(() => expect(writes()).toHaveLength(1));
  expectPost(0, 'day', PREVIEW_JOB, 'text_checked');
});

it.each(['same job, newly returned metadata', 'new parse job with the same column names'] as const)(
  'invalidates the correction on a manual refresh with %s instead of silently downgrading to the old POST',
  async label => {
    mount(); await ready(); await mapping(); await textColumn();
    const next = { ...file(), job_id: label.startsWith('new') ? NEXT_PREVIEW_JOB : PREVIEW_JOB };
    await refreshFromDialog(next);
    assertStale();
    expect((screen.getByRole('textbox', { name: '逻辑表名 CSV' }) as HTMLInputElement).value).toBe('text_ledger');
    await textColumn('day');
    const current = await preview();
    expect(within(current).getByText('day · date → 文本（string）', { exact: true })).toBeTruthy();
    confirm(current); await waitFor(() => expect(writes()).toHaveLength(1));
    expectPost(0, 'day', next.job_id);
    await waitFor(() => expect(fileReads()).toHaveLength(3));
  },
);

it('allows the original no-override POST only after explicitly cancelling an invalidated correction', async () => {
  mount(); await ready(); await mapping(); await textColumn();
  await refreshFromDialog({ ...file(), job_id: NEXT_PREVIEW_JOB });
  assertStale();
  fireEvent.click(screen.getByRole('button', { name: '取消文本校正' }));
  const current = await preview();
  expect(within(current).queryByRole('list', { name: '列类型校正' })).toBeNull();
  confirm(current); await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0);
});

it('keeps a correction and its old confirmation unusable after a failed metadata refresh', async () => {
  mount(); await ready(); await mapping(); await textColumn();
  const dialog = await preview(); holdNextFile = true;
  fireEvent.click(within(dialog).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(heldFile).not.toBeNull());
  const held = heldFile;
  if (!held) throw new Error('Missing delayed synthetic refresh');
  await act(async () => { held.reject(new ApiError({ status: 503, code: 'service_unavailable',
    message: '合成刷新暂不可用' })); await held.promise.catch(() => undefined); });
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(screen.queryByRole('button', { name: '预览落地' })).toBeNull();
  expect(screen.queryByRole('combobox', { name: PICKER })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it('does not transfer a correction or confirmation to another returned source', async () => {
  mount(); await ready(); await mapping(); await textColumn();
  await refreshFromDialog({ ...file(), source_id: OTHER_SOURCE, job_id: NEXT_PREVIEW_JOB });
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  expect(writes()).toHaveLength(0);
  await mapping();
  const picker = screen.getByRole('combobox', { name: PICKER }) as HTMLSelectElement;
  expect(picker.value).toBe('');
  expect(writes()).toHaveLength(0);
});

it('does not transfer the correction to another version or restore it on return', async () => {
  mount(); await ready(); await mapping(); await textColumn(); await preview();
  fireEvent.click(screen.getByRole('link', { name: '另一合成文件' })); await ready(OTHER);
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  fireEvent.click(screen.getByRole('link', { name: '原合成文件' })); await ready();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  await mapping();
  expect((screen.getByRole('combobox', { name: PICKER }) as HTMLSelectElement).value).toBe('');
  expect(writes()).toHaveLength(0);
});

it.each(['user', 'tenant'] as const)('discards an unsubmitted correction when the current %s changes', async identity => {
  mount(); await ready(); await mapping(); await textColumn(); await preview();
  me = identity === 'user'
    ? { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000c10' } }
    : { ...me, tenant: { ...me.tenant, id: '00000000-0000-4000-8000-000000000c11' } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(fake.request.mock.calls.filter(([method, path]) =>
    method === 'GET' && path === '/me')).toHaveLength(2));
  await ready();
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  await mapping(); expect((screen.getByRole('combobox', { name: PICKER }) as HTMLSelectElement).value).toBe('');
  expect(writes()).toHaveLength(0);
});

const unavailable: [string, () => void][] = [
  ['tier 2', () => { me = { ...me, deployment: { ...me.deployment, tier: 2 } }; }],
  ['tier 3', () => { me = { ...me, deployment: { ...me.deployment, tier: 3 } }; }],
  ['worker unavailable', () => { me = { ...me, deployment: { ...me.deployment, worker: false } }; }],
  ['management feature absent', () => { me = { ...me, features: [] }; }],
  ['source not manageable', () => { sources[SOURCE] = { ...source(), my_actions: ['discover'] }; }],
  ['source not a file source', () => { sources[SOURCE] = { ...source(), type: 'postgresql' }; }],
  ['source disabled', () => { sources[SOURCE] = { ...source(), lifecycle: 'disabled' }; }],
  ['returned source identity mismatch', () => { sources[SOURCE] = { ...source(), id: OTHER_SOURCE }; }],
  ['file not ready', () => { versions[VERSION] = { ...file(), status: 'failed' }; }],
  ['original removed', () => { versions[VERSION] = { ...file(), original_deleted_at: '2026-12-24T00:02:00Z' }; }],
  ['missing user', () => { me = { ...me, user: { ...me.user, id: '' } }; }],
  ['invalid user UUID', () => { me = { ...me, user: { ...me.user, id: 'synthetic-user' } }; }],
  ['missing tenant', () => { me = { ...me, tenant: { ...me.tenant, id: '' } }; }],
  ['invalid tenant UUID', () => { me = { ...me, tenant: { ...me.tenant, id: 'synthetic-tenant' } }; }],
];
function tryMapping(): void {
  const checkbox = screen.queryAllByRole('checkbox', { name: '选择落地' })
    .find(control => !(control as HTMLInputElement).disabled);
  if (checkbox) fireEvent.click(checkbox);
  const textbox = screen.queryAllByRole('textbox', { name: '逻辑表名 CSV' })[0];
  if (textbox && !(textbox as HTMLInputElement).disabled) {
    fireEvent.change(textbox, { target: { value: 'text_ledger' } });
  }
}
it.each(unavailable)('keeps text correction unavailable when %s without hiding ordinary returned metadata', async (_label, change) => {
  change(); mount(); await ready(); tryMapping();
  expect(screen.getByText('day · date', { exact: true })).toBeTruthy();
  expectNoCorrection();
});

it.each([
  ['worker', () => { me = { ...me, deployment: { ...me.deployment, worker: false } }; }],
  ['tier', () => { me = { ...me, deployment: { ...me.deployment, tier: 2 } }; }],
  ['feature', () => { me = { ...me, features: [] }; }],
] as const)('closes the correction confirmation when refreshed session loses %s eligibility', async (_label, change) => {
  mount(); await ready(); await mapping(); await textColumn(); await preview();
  change(); fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(fake.request.mock.calls.filter(([method, path]) =>
    method === 'GET' && path === '/me')).toHaveLength(2));
  await ready();
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expectNoCorrection();
});

const unusableMetadata: [string, () => FileResponse][] = [
  ['missing preview job', () => ({ ...file(), job_id: null })],
  ['invalid preview job UUID', () => ({ ...file(), job_id: 'synthetic-parse' })],
  ['XLSX', () => ({ ...file(), format: 'xlsx', encoding: null, file_name: 'text-land.xlsx',
    options: { encoding: null, delimiter: 'auto', header: true, skip_rows: 0, format_hint: 'xlsx', sheets: ['CSV'] } })],
  ['unparsed sheet', () => ({ ...file(), sheets: [{ name: 'CSV', selected: false, hidden: false }] })],
  ['hidden sheet', () => ({ ...file(), sheets: [{ ...file().sheets[0], hidden: true }] })],
  ['two returned sheets', () => ({ ...file(), sheets: [...file().sheets,
    { name: 'Other', selected: false, hidden: false }] })],
  ['duplicate CSV sheets', () => ({ ...file(), sheets: [...file().sheets, ...file().sheets] })],
  ['fractional row count', () => ({ ...file(), sheets: [{ ...file().sheets[0], rows: 1.5 }] })],
  ['negative row count', () => ({ ...file(), sheets: [{ ...file().sheets[0], rows: -1 }] })],
  ['row count beyond parser cap', () => ({ ...file(), sheets: [{ ...file().sheets[0], rows: 2000001 }] })],
  ['zero column count', () => ({ ...file(), sheets: [{ ...file().sheets[0], cols: 0 }] })],
  ['column count mismatch', () => ({ ...file(), sheets: [{ ...file().sheets[0], cols: 2 }] })],
  ['duplicate normalized column names', () => withColumns([
    { name: 'day', type: 'date', logical_type: 'date' }, { name: 'day', type: 'integer', logical_type: 'integer' },
  ])],
  ['uppercase column name', () => withColumns([{ name: 'Day', type: 'date', logical_type: 'date' }])],
  ['punctuation in column name', () => withColumns([{ name: 'day-code', type: 'date', logical_type: 'date' }])],
  ['missing normalized column name', () => withColumns([{ type: 'date', logical_type: 'date' }])],
  ['empty normalized column name', () => withColumns([{ name: '', type: 'date', logical_type: 'date' }])],
  ['missing original type', () => withColumns([{ name: 'day', logical_type: 'date' }])],
  ['missing logical type', () => withColumns([{ name: 'day', type: 'date' }])],
  ['mismatched original and logical type', () => withColumns([{ name: 'day', type: 'integer', logical_type: 'date' }])],
  ['unsupported inferred kind', () => withColumns([{ name: 'day', type: 'unknown', logical_type: 'unknown' }])],
  ['decimal scale greater than precision', () => withColumns([{ name: 'amount', type: 'decimal', logical_type: 'decimal(2,3)' }])],
  ['noncanonical decimal precision', () => withColumns([{ name: 'amount', type: 'decimal', logical_type: 'decimal(08,2)' }])],
  ['an unexpected descriptor field', () => withColumns([{ name: 'day', type: 'date', logical_type: 'date', nullable: true }])],
  ['one unverified descriptor among otherwise valid columns', () => withColumns([
    { name: 'day', type: 'date', logical_type: 'date' }, { name: 'note', type: 'string' },
  ])],
];
// These malformed/unsupported metadata responses exercise read-only refusal.
// They are not represented as successful parse output or a way to change the API.
it.each(unusableMetadata)('does not offer text correction from %s', async (_label, build) => {
  versions[VERSION] = build(); mount(); await ready(); tryMapping(); expectNoCorrection();
});

it.each(['file', 'source'] as const)('does not derive a correction from a mismatched or invalid returned %s identity', async identity => {
  versions[VERSION] = identity === 'file' ? { ...file(), id: OTHER } : { ...file(), source_id: 'unverified-source' };
  mount();
  await screen.findByText('文件版本与当前地址不一致，请刷新核对。', { exact: true });
  expect(sourceReads()).toHaveLength(0); expectNoCorrection();
});

it('retains an invalidated draft rather than converting a vanished column to a no-override submission', async () => {
  mount(); await ready(); await mapping(); await textColumn();
  await refreshFromDialog({ ...withColumns([
    { name: 'code', type: 'integer', logical_type: 'integer' },
    { name: 'note', type: 'string', logical_type: 'string' },
  ]), job_id: NEXT_PREVIEW_JOB });
  assertStale();
  const picker = screen.getByRole('combobox', { name: PICKER }) as HTMLSelectElement;
  expect(Array.from(picker.options).some(option => option.value === 'day')).toBe(false);
  await textColumn('code');
  const current = await preview(); confirm(current);
  await waitFor(() => expect(writes()).toHaveLength(1)); expectPost(0, 'code', NEXT_PREVIEW_JOB);
});

it('treats only the exact override rejection as unaccepted and requires a manual fresh preview and new choice', async () => {
  postError = new ApiError({ status: 409, code: 'file_version_not_ready',
    message: '合成预览变化', details: { limit: 'preview_changed' } });
  mount(); await ready(); await mapping(); await textColumn();
  const old = await preview(); confirm(old);
  await screen.findByText(PREVIEW_CHANGED, { exact: true });
  expect(writes()).toHaveLength(1); expectPost(0, 'day');
  expect(screen.queryByText(UNCERTAIN, { exact: true })).toBeNull();
  expect(fileReads()).toEqual(['/file-versions/' + VERSION]);
  expectLocked();
  holdNextFile = true;
  fireEvent.click(screen.getByRole('button', { name: REFRESH_CHANGED }));
  await waitFor(() => expect(heldFile).not.toBeNull());
  expect(writes()).toHaveLength(1);
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  const next = { ...file(), job_id: NEXT_PREVIEW_JOB };
  versions[VERSION] = next;
  const held = heldFile;
  if (!held) throw new Error('Missing the owned rejection recovery response');
  await act(async () => { held.resolve(structuredClone(next)); await held.promise; });
  await ready(); assertStale(1);
  expect(fileReads()).toHaveLength(2);
  await textColumn('day');
  const current = await preview();
  expect(within(current).getByText('day · date → 文本（string）', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(1);
  postError = null; confirm(current);
  await screen.findByText('已提交落地任务，请在任务中心核对执行结果。', { exact: true });
  expect(writes()).toHaveLength(2); expectPost(1, 'day', NEXT_PREVIEW_JOB);
});

const ambiguousErrors: [string, () => Error][] = [
  ['missing details', () => new ApiError({ status: 409, code: 'file_version_not_ready', message: '合成未就绪' })],
  ['different fixed limit', () => new ApiError({ status: 409, code: 'file_version_not_ready',
    message: '合成未就绪', details: { limit: 'other' } })],
  ['non-object details', () => new ApiError({ status: 409, code: 'file_version_not_ready',
    message: '合成未就绪', details: 'preview_changed' })],
  ['non-string limit', () => new ApiError({ status: 409, code: 'file_version_not_ready',
    message: '合成未就绪', details: { limit: ['preview_changed'] } })],
  ['different error code', () => new ApiError({ status: 409, code: 'version_conflict',
    message: '合成冲突', details: { limit: 'preview_changed' } })],
  ['different HTTP status', () => new ApiError({ status: 422, code: 'file_version_not_ready',
    message: '合成校验失败', details: { limit: 'preview_changed' } })],
  ['service error', () => new ApiError({ status: 503, code: 'service_unavailable', message: '合成服务暂不可用' })],
  ['unknown network outcome', () => new Error('Owned synthetic unknown network outcome')],
];
it.each(ambiguousErrors)('keeps an override locked after %s rather than classifying it as a retryable preview change', async (_label, build) => {
  postError = build(); mount(); await ready(); await mapping(); await textColumn();
  confirm(await preview());
  await screen.findByText(UNCERTAIN, { exact: true });
  expectPost(0, 'day'); expectLocked();
  expect(screen.queryByText(PREVIEW_CHANGED, { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: REFRESH_CHANGED })).toBeNull();
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(fileReads()).toHaveLength(1);
  versions[VERSION] = { ...file(), job_id: NEXT_PREVIEW_JOB };
  manualRefresh(); await waitFor(() => expect(fileReads()).toHaveLength(2));
  await ready(); expectLocked();
  expect(writes()).toHaveLength(1);
});

it('does not unlock the ordinary no-override request on the new preview_changed error detail', async () => {
  postError = new ApiError({ status: 409, code: 'file_version_not_ready',
    message: '合成未就绪', details: { limit: 'preview_changed' } });
  mount(); await ready(); await mapping(); confirm(await preview());
  await screen.findByText(UNCERTAIN, { exact: true });
  expectPost(0); expectLocked();
  expect(screen.queryByText(PREVIEW_CHANGED, { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: REFRESH_CHANGED })).toBeNull();
  expect(fileReads()).toHaveLength(1);
});

it.each([
  ['null', null], ['empty object', {}], ['invalid task identifier', { job_id: 'not-a-job' }],
  ['previous preview task', { job_id: PREVIEW_JOB }], ['numeric identifier', { job_id: 23 }],
  ['array receipt', []],
] as const)('keeps an accepted-looking %s receipt locked without resubmission or a success claim', async (_label, receipt) => {
  postReceipt = receipt; mount(); await ready(); await mapping(); await textColumn();
  confirm(await preview());
  await screen.findByText(BAD_RECEIPT, { exact: true });
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  expectPost(0, 'day'); expectLocked();
  expect(screen.queryByRole('link', { name: '在任务中心查看落地进度' })).toBeNull();
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(screen.queryByText('落地已完成', { exact: true })).toBeNull();
  manualRefresh(); await waitFor(() => expect(fileReads()).toHaveLength(3));
  await ready(); expectLocked();
});

it('deduplicates two clicks on the existing explicit confirmation while its single mock POST is pending', async () => {
  holdPost = deferred<unknown>(); mount(); await ready(); await mapping(); await textColumn();
  const dialog = await preview();
  const button = within(dialog).getByRole('button', { name: '确认提交' });
  fireEvent.click(button); fireEvent.click(button);
  await waitFor(() => expect(writes()).toHaveLength(1));
  expectPost(0, 'day'); expectLocked();
  expect(fileReads()).toHaveLength(1);
  const held = holdPost;
  if (!held) throw new Error('Missing delayed owned acceptance');
  await act(async () => { held.resolve({ job_id: LAND_JOB }); await held.promise; });
  await screen.findByText('已提交落地任务，请在任务中心核对执行结果。', { exact: true });
  expect(writes()).toHaveLength(1);
});

it('ignores a late acceptance after navigation without submitting either the other or returned original file again', async () => {
  holdPost = deferred<unknown>(); mount(); await ready(); await mapping(); await textColumn();
  confirm(await preview()); await waitFor(() => expect(writes()).toHaveLength(1));
  fireEvent.click(screen.getByRole('link', { name: '另一合成文件' })); await ready(OTHER);
  const held = holdPost;
  if (!held) throw new Error('Missing delayed owned acceptance');
  await act(async () => { held.resolve({ job_id: LAND_JOB }); await held.promise; });
  expect(screen.queryByText('已提交落地任务，请在任务中心核对执行结果。', { exact: true })).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  fireEvent.click(screen.getByRole('link', { name: '原合成文件' })); await ready();
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  expect(writes()).toHaveLength(1); expectPost(0, 'day');
});
