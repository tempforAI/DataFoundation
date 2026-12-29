import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, RouterProvider, Routes } from 'react-router';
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
type Deferred = { promise: Promise<unknown>; resolve: (value: unknown) => void; reject: (error: unknown) => void };
// Ordinary metadata fixtures only. The original reparse interaction, when explicitly
// exercised, is one mocked POST. There are no uploads, files, database or real network.
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  upload: vi.fn<(path: string, body: FormData, signal?: AbortSignal) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request, uploadForm: fake.upload,
}));

const VERSION = '00000000-0000-4000-8000-000000000d01';
const OTHER_VERSION = '00000000-0000-4000-8000-000000000d02';
const SOURCE = '00000000-0000-4000-8000-000000000d03';
const OTHER_SOURCE = '00000000-0000-4000-8000-000000000d04';
const PARSE_JOB = '00000000-0000-4000-8000-000000000d05';
const NEW_JOB = '00000000-0000-4000-8000-000000000d06';
const OTHER_JOB = '00000000-0000-4000-8000-000000000d07';
const USER = '00000000-0000-4000-8000-000000000d08';
const TENANT = '00000000-0000-4000-8000-000000000d09';
const OTHER_USER = '00000000-0000-4000-8000-000000000d10';
const REPARSE = '/file-versions/' + VERSION + '/reparse';
const EXPLANATION = '解析时，后续记录的列数多于首条有效记录。请核对分隔符；如果开头有说明行，也请核对需要跳过的记录数。';
const GENERIC = '解析未完成：file_parse_failed';
const UNPUBLISHED = 'synthetic-unpublished-detail';
const ACCEPTED = '已提交重新解析任务，尚不能把旧结构作为本次预览。';
const UNCERTAIN = '未能确认重新解析是否受理，请在任务中心核对，请勿重复提交。';

function member(): Me {
  return {
    user: { id: USER, name: '解析提示合成成员', email: 'csv-reason@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '解析提示合成机构' }, features: ['df.source.manage'],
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
    id, key: id === SOURCE ? 'csv_reason' : 'other_csv_reason',
    name: id === SOURCE ? '解析提示合成源' : '另一解析提示合成源',
    type: 'file', description: '', config: {}, config_redacted: false, credentials: {},
    allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null,
      config_version_tested: 1, needs_retest: false },
    discovery: { status: 'stale', discovered_at: null, last_seq: null, truncated: false },
    config_version: 1, owner: { id: USER, name: '解析提示合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}
function storedOptions(delimiter = ','): Record<string, unknown> {
  return { encoding: 'utf-8', delimiter, header: true, skip_rows: 0, format_hint: 'csv', sheets: [] };
}
function previousSheets(): FileResponse['sheets'] {
  return [{ name: 'CSV', selected: true, hidden: false, rows: 2, cols: 1,
    columns: [{ name: 'code', type: 'string', logical_type: 'string' }] }];
}
function failed(patch: Partial<FileResponse> = {}): FileResponse {
  return {
    id: VERSION, source_id: SOURCE, file_name: 'csv-reason.csv', size_bytes: 64, sha256: '0'.repeat(64),
    format: 'csv', encoding: 'utf-8', encoding_confidence: null, options: storedOptions(),
    sheets: previousSheets(), status: 'failed', error_code: 'file_parse_failed',
    error_details: { csv_parse_reason: 'inconsistent_columns' }, job_id: PARSE_JOB,
    original_deleted_at: null, created_at: '2026-12-24T00:00:00Z', parsed_at: '2026-12-24T00:00:03Z', ...patch,
  };
}
function readyFile(): FileResponse {
  return {
    ...failed(), status: 'ready', error_code: '', error_details: null, parsed_at: '2026-12-24T00:00:01Z',
    sheets: previousSheets(),
  };
}
function newFailure(patch: Partial<FileResponse> = {}): FileResponse {
  return failed({ job_id: NEW_JOB, options: storedOptions(';'), ...patch });
}
function deferred(): Deferred {
  let resolve!: (value: unknown) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
let me: Me;
let versions: Record<string, unknown>;
let sources: Record<string, unknown>;
let holdNextFile: boolean;
let holdNextSource: boolean;
let heldFile: Deferred | null;
let heldSource: Deferred | null;
let heldPost: Deferred | null;
let allowReparse: boolean;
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
    || path === '/file-versions/' + VERSION || path === '/file-versions/' + OTHER_VERSION
    || path === '/sources/' + SOURCE || path === '/sources/' + OTHER_SOURCE;
}
beforeEach(() => {
  me = member();
  versions = { [VERSION]: failed(), [OTHER_VERSION]: {
    ...readyFile(), id: OTHER_VERSION, source_id: OTHER_SOURCE, file_name: 'other-reason.csv', job_id: OTHER_JOB,
  } };
  sources = { [SOURCE]: source(), [OTHER_SOURCE]: source(OTHER_SOURCE) };
  holdNextFile = false; holdNextSource = false; heldFile = null; heldSource = null;
  heldPost = null; allowReparse = false; unexpected = [];
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET' && allowedGet(path)) {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path.startsWith('/sources/')) {
        if (holdNextSource) { holdNextSource = false; heldSource = deferred(); return heldSource.promise; }
        return structuredClone(sources[path.slice('/sources/'.length)]);
      }
      if (holdNextFile) { holdNextFile = false; heldFile = deferred(); return heldFile.promise; }
      return structuredClone(versions[path.slice('/file-versions/'.length)]);
    }
    if (allowReparse && method === 'POST' && path === REPARSE && heldPost !== null) return heldPost.promise;
    unexpected.push(method + ' ' + path);
    throw new Error('Request outside the fixed ordinary CSV reason fixture');
  });
  fake.upload.mockReset().mockImplementation(async () => {
    throw new Error('This read-only metadata fixture does not upload files');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  const unpublishedWasVisible = document.body.textContent?.includes(UNPUBLISHED) === true;
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.request.mock.calls.every(([method, path]) =>
    method === 'GET' ? allowedGet(path) : allowReparse && method === 'POST' && path === REPARSE)).toBe(true);
  if (!allowReparse) expect(writes()).toHaveLength(0);
  expect(fake.upload).not.toHaveBeenCalled();
  // The new advice does not fetch jobs, data rows, an extra preview or a new endpoint.
  expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && /^\/jobs\//.test(path))).toHaveLength(0);
  expect(unpublishedWasVisible).toBe(false);
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const { refresh } = useSession();
  return <>
    <Link to={'/file-versions/' + OTHER_VERSION}>另一合成版本</Link>
    <Link to={'/file-versions/' + VERSION}>原合成版本</Link>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(): void {
  render(<SessionProvider><MemoryRouter initialEntries={['/file-versions/' + VERSION]}>
    <Tools /><Routes><Route path="/file-versions/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter></SessionProvider>);
}
async function settled(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}
async function ready(name = 'csv-reason.csv', sourceId = SOURCE): Promise<void> {
  await screen.findByText(name, { exact: true });
  await waitFor(() => expect(sourceReads()).toContain('/sources/' + sourceId));
  await settled();
}
function noAdvice(): void {
  expect(screen.queryByText(EXPLANATION, { exact: true })).toBeNull();
}
function advice(): void {
  expect(screen.getAllByText(EXPLANATION, { exact: true })).toHaveLength(1);
  expect(screen.getByText(GENERIC, { exact: true })).toBeTruthy();
  expect(document.body.textContent).not.toContain(UNPUBLISHED);
}
function refreshFile(): void {
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
}
async function resolveFile(value: unknown): Promise<void> {
  const held = heldFile;
  if (!held) throw new Error('Missing the owned pending file read');
  await act(async () => { held.resolve(value); await held.promise; });
  await settled();
}
async function startReparse(): Promise<void> {
  allowReparse = true; heldPost = deferred(); versions[VERSION] = readyFile();
  mount(); await ready(); noAdvice();
  const button = screen.getByRole('button', { name: '修改解析选项' }) as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  const editor = await screen.findByRole('dialog', { name: '修改 CSV 解析选项' });
  fireEvent.change(within(editor).getByRole('combobox', { name: 'CSV 分隔符' }), { target: { value: ';' } });
  expect(writes()).toHaveLength(0);
  fireEvent.click(within(editor).getByRole('button', { name: '核对修改' }));
  const confirmation = await screen.findByRole('dialog', { name: '确认重新解析' });
  expect(writes()).toHaveLength(0);
  fireEvent.click(within(confirmation).getByRole('button', { name: '确认重新解析' }));
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0]?.slice(0, 2)).toEqual(['POST', REPARSE]);
  expect(writes()[0]?.[2]?.body).toEqual({ options: {
    encoding: 'utf-8', delimiter: ';', skip_rows: 0, header: true, format: 'csv', sheets: [],
  } });
  noAdvice();
}
async function finishReparse(next: unknown, receipt: unknown = { job_id: NEW_JOB }): Promise<void> {
  versions[VERSION] = next;
  const held = heldPost;
  if (!held) throw new Error('Missing the owned pending reparse mock');
  await act(async () => { held.resolve(receipt); await held.promise; });
  await waitFor(() => expect(fileReads()).toHaveLength(2));
  await settled();
}
function oneReparseOnly(): void {
  expect(writes()).toHaveLength(1);
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(screen.queryByRole('button', { name: '预览落地' })).toBeNull();
}

it('shows only the fixed ordinary CSV advice through the real app route and keeps the original error', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    await screen.findByText(EXPLANATION, { exact: true }); advice();
    expect(fileReads()).toEqual(['/file-versions/' + VERSION]);
    expect(sourceReads()).toEqual(['/sources/' + SOURCE]);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('button', { name: '确认重新解析' })).toBeNull();
    expect(screen.queryByRole('button', { name: '预览落地' })).toBeNull();
    expect(writes()).toHaveLength(0);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('does not create a new route permission to display the advice', async () => {
  me = { ...me, features: [] };
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await screen.findByText('你没有进入此页面的权限', { exact: true });
    noAdvice(); expect(fileReads()).toHaveLength(0); expect(sourceReads()).toHaveLength(0);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('offers read-only advice after a first failure with unknown format without opening CSV reparse', async () => {
  versions[VERSION] = failed({ format: null, encoding: '', sheets: [], options: {
    encoding: null, delimiter: 'auto', header: true, skip_rows: 0, format_hint: null, sheets: [],
  } });
  mount(); await ready();
  await screen.findByText(EXPLANATION, { exact: true }); advice();
  expect(screen.queryByText('CSV 重新解析', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: '修改解析选项' })).toBeNull();
  expect(screen.queryByRole('button', { name: '预览落地' })).toBeNull();
  expect(fileReads()).toHaveLength(1);
});

it('does not require or grant a write action merely to read the fixed advice', async () => {
  sources[SOURCE] = { ...source(), my_actions: ['discover'] };
  me = { ...me, features: [], deployment: { ...me.deployment, tier: 2, worker: false } };
  mount(); await ready();
  await screen.findByText(EXPLANATION, { exact: true }); advice();
  expect(screen.queryByRole('button', { name: '修改解析选项' })).toBeNull();
  expect(screen.queryByRole('button', { name: '预览落地' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it('does not preset parsing parameters from the advice and hides it while the existing editor is open', async () => {
  mount(); await ready(); await screen.findByText(EXPLANATION, { exact: true });
  const edit = screen.getByRole('button', { name: '修改解析选项' }) as HTMLButtonElement;
  await waitFor(() => expect(edit.disabled).toBe(false)); fireEvent.click(edit);
  const dialog = await screen.findByRole('dialog', { name: '修改 CSV 解析选项' });
  noAdvice();
  expect((within(dialog).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('utf-8');
  expect((within(dialog).getByRole('combobox', { name: 'CSV 分隔符' }) as HTMLSelectElement).value).toBe(',');
  expect((within(dialog).getByRole('textbox', { name: '跳过开头的记录数' }) as HTMLInputElement).value).toBe('0');
  expect((within(dialog).getByRole('checkbox', { name: '将跳过后的首条非空记录作为表头' }) as HTMLInputElement).checked).toBe(true);
  expect(writes()).toHaveLength(0);
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await screen.findByText(EXPLANATION, { exact: true }); advice();
  expect(fileReads()).toHaveLength(1);
});

const unknownDetails: [string, unknown][] = [
  ['historical null', null],
  ['empty object', {}],
  ['different reason', { csv_parse_reason: UNPUBLISHED }],
  ['null reason', { csv_parse_reason: null }],
  ['numeric reason', { csv_parse_reason: 2 }],
  ['array reason', { csv_parse_reason: ['inconsistent_columns'] }],
  ['different key', { parse_reason: 'inconsistent_columns' }],
  ['mixed extra key', { csv_parse_reason: 'inconsistent_columns', detail: UNPUBLISHED }],
  ['legacy limit only', { limit: 'inconsistent_columns' }],
  ['string details', UNPUBLISHED],
  ['array details', [{ csv_parse_reason: 'inconsistent_columns' }]],
];
it.each(unknownDetails)('keeps %s generic instead of guessing or echoing a reason', async (_label, details) => {
  versions[VERSION] = { ...failed(), error_details: details };
  mount(); await ready(); noAdvice();
  expect(screen.getByText(GENERIC, { exact: true })).toBeTruthy();
  expect(document.body.textContent).not.toContain(UNPUBLISHED);
});

it.each(['ready', 'uploaded', 'pending', 'parsing', 'landing', 'deleted'])(
  'does not apply failure advice to %s status', async status => {
    versions[VERSION] = failed({ status }); mount(); await ready(); noAdvice();
  },
);
it.each([
  ['workbook', 'xlsx'], ['unrecognized', 'json'], ['uppercase', 'CSV'], ['blank', ''],
] as const)('does not infer CSV from the %s format or filename', async (_label, format) => {
  versions[VERSION] = format === 'xlsx'
    ? failed({ format, encoding: '', sheets: [{ ...previousSheets()[0], name: 'Sheet1' }] })
    : failed({ format });
  mount(); await ready(); noAdvice();
});
it.each([
  ['empty', ''], ['file_too_large', 'file_too_large'], ['file_corrupt', 'file_corrupt'],
] as const)('does not reinterpret the error code %s', async (_label, errorCode) => {
  versions[VERSION] = failed({ error_code: errorCode }); mount(); await ready(); noAdvice();
});
it.each([
  ['missing', null], ['empty', ''], ['malformed', 'not-a-job'], ['number', 23],
] as const)('does not attribute a reason to unverified job %s', async (_label, jobId) => {
  versions[VERSION] = { ...failed(), job_id: jobId }; mount(); await ready(); noAdvice();
});

it.each([
  ['empty user', 'user', ''], ['invalid user', 'user', 'not-a-user'],
  ['empty tenant', 'tenant', ''], ['invalid tenant', 'tenant', 'not-a-tenant'],
] as const)('does not carry advice without %s identity', async (_label, identity, value) => {
  me = identity === 'user' ? { ...me, user: { ...me.user, id: value } }
    : { ...me, tenant: { ...me.tenant, id: value } };
  mount(); await ready(); noAdvice();
});

it.each([
  ['another returned version', { id: OTHER_VERSION }],
  ['invalid returned version', { id: 'not-a-version' }],
  ['invalid returned source', { source_id: 'not-a-source' }],
] as const)('does not attach a reason to %s', async (_label, patch) => {
  versions[VERSION] = { ...failed(), ...patch }; mount();
  await screen.findByText('文件版本与当前地址不一致，请刷新核对。', { exact: true });
  noAdvice(); expect(sourceReads()).toHaveLength(0);
});

it.each([
  ['another returned source', { ...source(), id: OTHER_SOURCE }],
  ['invalid returned source', { ...source(), id: 'not-a-source' }],
  ['non-file source', { ...source(), type: 'postgres' }],
])('does not attach file advice to %s metadata', async (_label, metadata) => {
  sources[SOURCE] = metadata; mount(); await ready(); noAdvice();
});

it('waits for the existing source read before showing advice, without adding a request', async () => {
  holdNextSource = true; mount();
  await screen.findByText('csv-reason.csv', { exact: true });
  await waitFor(() => expect(heldSource).not.toBeNull()); noAdvice();
  const held = heldSource;
  if (!held) throw new Error('Missing the owned pending source read');
  await act(async () => { held.resolve(source()); await held.promise; });
  await screen.findByText(EXPLANATION, { exact: true }); advice();
  expect(fileReads()).toHaveLength(1); expect(sourceReads()).toHaveLength(1);
});

it('does not use a file reason when the existing source read fails', async () => {
  holdNextSource = true; mount();
  await screen.findByText('csv-reason.csv', { exact: true });
  await waitFor(() => expect(heldSource).not.toBeNull());
  const held = heldSource;
  if (!held) throw new Error('Missing the owned pending source read');
  await act(async () => { held.reject(new Error('Owned synthetic source read failed')); await held.promise.catch(() => undefined); });
  await settled(); noAdvice();
});

it('hides the old advice during a manual refresh and does not retain it after a successful parse', async () => {
  mount(); await ready(); await screen.findByText(EXPLANATION, { exact: true });
  holdNextFile = true; refreshFile(); await waitFor(() => expect(heldFile).not.toBeNull());
  noAdvice(); expect(writes()).toHaveLength(0);
  await resolveFile(readyFile()); await ready(); noAdvice();
  expect(screen.queryByText(GENERIC, { exact: true })).toBeNull();
  expect(fileReads()).toHaveLength(2);
});

it('hides the old advice after a failed refresh instead of treating old metadata as fresh', async () => {
  mount(); await ready(); await screen.findByText(EXPLANATION, { exact: true });
  holdNextFile = true; refreshFile(); await waitFor(() => expect(heldFile).not.toBeNull());
  noAdvice();
  const held = heldFile;
  if (!held) throw new Error('Missing the owned pending refresh');
  await act(async () => { held.reject(new ApiError({ status: 503, code: 'service_unavailable',
    message: '合成暂不可用' })); await held.promise.catch(() => undefined); });
  await settled(); noAdvice();
  expect(screen.queryByText('csv-reason.csv', { exact: true })).toBeNull();
  expect(fileReads()).toHaveLength(2);
});

it('ignores a delayed old version response after navigating to another ordinary version', async () => {
  holdNextFile = true; mount();
  await screen.findByRole('link', { name: '另一合成版本' });
  await waitFor(() => expect(heldFile).not.toBeNull());
  fireEvent.click(screen.getByRole('link', { name: '另一合成版本' }));
  await ready('other-reason.csv', OTHER_SOURCE); noAdvice();
  await resolveFile(failed()); noAdvice();
  expect(screen.getByText('other-reason.csv', { exact: true })).toBeTruthy();
  expect(screen.queryByText('csv-reason.csv', { exact: true })).toBeNull();
  expect(fileReads()).toEqual(['/file-versions/' + VERSION, '/file-versions/' + OTHER_VERSION]);
});

it('drops old advice on an identity change until that identity has a fresh response', async () => {
  mount(); await ready(); await screen.findByText(EXPLANATION, { exact: true });
  holdNextFile = true; me = { ...me, user: { ...me.user, id: OTHER_USER } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(heldFile).not.toBeNull()); noAdvice();
  await resolveFile(readyFile()); await ready(); noAdvice();
  expect(fileReads()).toHaveLength(2); expect(writes()).toHaveLength(0);
});

it('shows advice for a fresh failed result only after the original manual reparse receipt and all six options match', async () => {
  await startReparse();
  expect(fileReads()).toHaveLength(1);
  await finishReparse(newFailure());
  await screen.findByText(ACCEPTED, { exact: true });
  await screen.findByText(EXPLANATION, { exact: true });
  expect(screen.getAllByText(EXPLANATION, { exact: true })).toHaveLength(1);
  expect(screen.getByText('本次重新解析未完成，旧结构不会作为本次结果展示。', { exact: true })).toBeTruthy();
  expect(screen.getByRole('link', { name: '在任务中心查看重新解析进度' })
    .getAttribute('href')).toBe('/tasks?job=' + NEW_JOB);
  oneReparseOnly(); expect(fileReads()).toHaveLength(2);
});

it.each([
  ['previous preview', PARSE_JOB], ['different valid job', OTHER_JOB], ['invalid job', 'not-a-job'],
])('does not use the %s result as a new failed reparse', async (_label, jobId) => {
  await startReparse(); await finishReparse(newFailure({ job_id: jobId }));
  await screen.findByText(ACCEPTED, { exact: true }); noAdvice(); oneReparseOnly();
});

const changedStoredOptions: [string, Record<string, unknown>][] = [
  ['encoding', { ...storedOptions(';'), encoding: 'gb18030' }],
  ['delimiter', storedOptions(',')],
  ['skip_rows', { ...storedOptions(';'), skip_rows: 1 }],
  ['header', { ...storedOptions(';'), header: false }],
  ['format_hint', { ...storedOptions(';'), format_hint: null }],
  ['sheets', { ...storedOptions(';'), sheets: ['CSV'] }],
];
it.each(changedStoredOptions)('does not attribute advice to a reparse with mismatched %s', async (_label, options) => {
  await startReparse(); await finishReparse(newFailure({ options }));
  await screen.findByText(ACCEPTED, { exact: true }); noAdvice(); oneReparseOnly();
});

it('does not treat a new local receipt with unknown format as an identified CSV reparse', async () => {
  await startReparse(); await finishReparse(newFailure({ format: null, encoding: '' }));
  await screen.findByText(ACCEPTED, { exact: true }); noAdvice(); oneReparseOnly();
});

it('does not attribute a reparse reason to a different returned source', async () => {
  await startReparse(); await finishReparse(newFailure({ source_id: OTHER_SOURCE }));
  await screen.findByText('返回的文件来源与提交时不一致。请核对文件来源；未显示本次预览，也不会重新提交。', { exact: true });
  noAdvice(); oneReparseOnly();
});

it.each([
  ['null receipt', null], ['empty receipt', {}], ['invalid receipt', { job_id: 'not-a-job' }],
  ['old job receipt', { job_id: PARSE_JOB }],
])('does not unlock a reason from an unverified %s', async (_label, receipt) => {
  await startReparse(); await finishReparse(newFailure(), receipt);
  noAdvice(); oneReparseOnly();
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
});

it('does not display a later reason after an uncertain original reparse outcome or auto-resend it', async () => {
  await startReparse();
  const held = heldPost;
  if (!held) throw new Error('Missing the owned uncertain reparse outcome');
  await act(async () => { held.reject(new Error('Owned synthetic unknown acceptance')); await held.promise.catch(() => undefined); });
  await screen.findByText(UNCERTAIN, { exact: true }); noAdvice();
  versions[VERSION] = newFailure(); refreshFile();
  await waitFor(() => expect(fileReads()).toHaveLength(2)); await settled();
  noAdvice(); oneReparseOnly();
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
});
