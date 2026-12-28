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
import { Tasks } from '../tasks/Tasks';
import type { Job } from '../tasks/workModel';
import { FileVersion } from './FileVersion';
import type { Source } from './types';

type FileResponse = components['schemas']['FileVersionResponse'];
type Deferred<T> = {
  promise: Promise<T>; resolve: (value: T) => void; reject: (error: unknown) => void;
};
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  upload: vi.fn<(path: string, body: FormData, signal?: AbortSignal) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request, uploadForm: fake.upload,
}));

const SOURCE = '00000000-0000-4000-8000-000000000b01';
const OTHER_SOURCE = '00000000-0000-4000-8000-000000000b02';
const VERSION = '00000000-0000-4000-8000-000000000b03';
const PREVIOUS = '00000000-0000-4000-8000-000000000b04';
const LAND_JOB = '00000000-0000-4000-8000-000000000b05';
const OTHER_VERSION = '00000000-0000-4000-8000-000000000b06';
const USER = '00000000-0000-4000-8000-000000000b07';
const TENANT = '00000000-0000-4000-8000-000000000b08';
const OTHER_USER = '00000000-0000-4000-8000-000000000b09';
const LAND = '/file-versions/' + VERSION + '/land';
const TRACK = '在任务中心查看落地进度';
const UNCERTAIN = '未能确认落地是否受理，请在任务中心核对，请勿重复提交。';
const BAD_RECEIPT = '提交回执缺少有效任务编号，请在任务中心核对，请勿重复提交。';

function member(): Me {
  return {
    user: { id: USER, name: '落地合成成员', email: 'receipt@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '落地合成机构' }, features: ['df.source.manage'],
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
    id, key: id === SOURCE ? 'synthetic_receipt' : 'synthetic_other',
    name: id === SOURCE ? '落地合成文件源' : '另一合成文件源',
    type: 'file', description: '', config: {}, config_redacted: false, credentials: {},
    allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null,
      config_version_tested: 1, needs_retest: false },
    discovery: { status: 'stale', discovered_at: null, last_seq: null, truncated: false },
    config_version: 1, owner: { id: USER, name: '落地合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}
function file(id = VERSION): FileResponse {
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'receipt.csv' : 'other-receipt.csv',
    size_bytes: 9, sha256: '0'.repeat(64), format: 'csv', encoding: 'utf-8',
    encoding_confidence: null,
    options: { encoding: 'utf-8', delimiter: ',', header: true, skip_rows: 0, format_hint: 'csv', sheets: [] },
    sheets: [{ name: 'CSV', hidden: false, selected: true, rows: 1, cols: 1,
      columns: [{ name: 'code', type: 'string' }] }],
    status: 'ready', error_code: '', error_details: null, job_id: PREVIOUS,
    original_deleted_at: null, created_at: '2026-12-24T00:00:00Z', parsed_at: '2026-12-24T00:00:01Z',
  };
}
function task(): Job {
  return {
    id: LAND_JOB, kind: 'file_ingest', kind_label: '文件解析或落地',
    target: { type: 'file_version', id: VERSION }, status: 'pending',
    attempts: 0, max_attempts: 4, run_at: '2026-12-24T00:00:00Z',
    started_at: null, finished_at: null, progress: null, result: null,
    last_error: '', requested_by: USER, cancelable: false,
    result_link: '/app/file-versions/' + VERSION, export_id: null,
  };
}
function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
let me: Me;
let versions: Record<string, FileResponse> & Record<typeof VERSION | typeof OTHER_VERSION, FileResponse>;
let currentTask: Job;
let receipt: unknown;
let postError: unknown;
let holdPost: Deferred<unknown> | null;
let holdNextFile: boolean;
let heldFile: Deferred<FileResponse> | null;
let unexpected: string[];

function writes(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
function taskReads(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/jobs/'));
}
function isAllowedGet(path: string): boolean {
  return path === '/me' || path === '/jobs?mine=true&status=running&limit=1'
    || path === '/notifications?unread=true&limit=1'
    || path === '/sources/' + SOURCE || path === '/sources/' + OTHER_SOURCE
    || path === '/file-versions/' + VERSION || path === '/file-versions/' + OTHER_VERSION
    || path === '/jobs?mine=true&limit=30&offset=0' || path === '/jobs/' + LAND_JOB;
}
beforeEach(() => {
  me = member(); versions = { [VERSION]: file(), [OTHER_VERSION]: file(OTHER_VERSION) };
  currentTask = task(); receipt = { job_id: LAND_JOB }; postError = null;
  holdPost = null; holdNextFile = false; heldFile = null; unexpected = [];
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET' && isAllowedGet(path)) {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/sources/' + SOURCE) return source();
      if (path === '/sources/' + OTHER_SOURCE) return source(OTHER_SOURCE);
      if (path === '/jobs?mine=true&limit=30&offset=0') return { items: [structuredClone(currentTask)], total: 1 };
      if (path === '/jobs/' + LAND_JOB) return structuredClone(currentTask);
      const id = path.slice('/file-versions/'.length);
      if (versions[id]) {
        if (holdNextFile) {
          holdNextFile = false; heldFile = deferred<FileResponse>(); return heldFile.promise;
        }
        return structuredClone(versions[id]);
      }
    }
    if (method === 'POST' && path === LAND) {
      if (postError !== null) throw postError;
      if (holdPost !== null) return holdPost.promise;
      if (typeof receipt === 'object' && receipt !== null && 'job_id' in receipt && receipt.job_id === LAND_JOB) {
        versions[VERSION] = { ...versions[VERSION], job_id: LAND_JOB };
      }
      return structuredClone(receipt);
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Request outside the fixed ordinary landing-receipt fixture');
  });
  fake.upload.mockReset().mockImplementation(async (path, body) => {
    if (path !== '/sources/' + SOURCE + '/files') {
      unexpected.push('UPLOAD ' + path); throw new Error('Upload outside the single fictional source');
    }
    const selected = body.get('file');
    if (!(selected instanceof File)) throw new Error('Expected an owned tiny synthetic File');
    versions[VERSION] = { ...file(), file_name: selected.name, size_bytes: selected.size,
      status: 'uploaded', format: null, encoding: '', parsed_at: null, sheets: [] };
    return { file_version_id: VERSION, job_id: PREVIOUS };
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
    method === 'GET' ? isAllowedGet(path) : method === 'POST' && path === LAND,
  )).toBe(true);
  for (const [path, body] of fake.upload.mock.calls) {
    expect(path).toBe('/sources/' + SOURCE + '/files');
    expect([...body.keys()]).toEqual(['file', 'options']);
    expect(body.get('options')).toBe('{}');
    const selected = body.get('file');
    expect(selected instanceof File).toBe(true);
    if (!(selected instanceof File)) throw new Error('Expected the synthetic upload File');
    expect(selected.size).toBeLessThanOrEqual(32);
  }
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const location = useLocation();
  const { me: current, refresh } = useSession();
  return <>
    <output data-testid="receipt-location">{location.pathname + location.search}</output>
    <output data-testid="receipt-user">{current.user.id}</output>
    <Link to={'/file-versions/' + OTHER_VERSION}>另一合成文件版本</Link>
    <Link to={'/file-versions/' + VERSION}>原合成文件版本</Link>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(): void {
  render(<SessionProvider><MemoryRouter initialEntries={['/file-versions/' + VERSION]}>
    <Tools /><Routes>
      <Route path="/file-versions/:id" element={<FileVersion />} />
      <Route path="/tasks" element={<Tasks />} />
    </Routes>
  </MemoryRouter></SessionProvider>);
}
async function ready(id = VERSION): Promise<void> {
  await screen.findByText(versions[id]?.file_name ?? 'missing synthetic filename', { exact: true });
  await waitFor(() => expect(fake.request.mock.calls.some(([method, path]) =>
    method === 'GET' && path === '/sources/' + SOURCE)).toBe(true));
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}
async function mapping(target = 'receipt_ledger'): Promise<HTMLElement> {
  const checkbox = screen.getByRole('checkbox', { name: '选择落地' }) as HTMLInputElement;
  await waitFor(() => expect(checkbox.disabled).toBe(false));
  if (!checkbox.checked) fireEvent.click(checkbox);
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 CSV' }), { target: { value: target } });
  const preview = screen.getByRole('button', { name: '预览落地' }) as HTMLButtonElement;
  await waitFor(() => expect(preview.disabled).toBe(false));
  fireEvent.click(preview);
  return await screen.findByRole('dialog', { name: '确认工作表落地' });
}
async function submit(target = 'receipt_ledger'): Promise<void> {
  const dialog = await mapping(target);
  expect(within(dialog).getByText('CSV → raw.' + target, { exact: true })).toBeTruthy();
  const count = writes().length;
  fireEvent.click(within(dialog).getByRole('button', { name: '确认提交' }));
  await waitFor(() => expect(writes()).toHaveLength(count + 1));
}
function expectLocked(count = 1): void {
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  for (const button of screen.queryAllByRole('button', { name: /^(预览落地|确认落地|确认提交)$/ })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(button);
  }
  for (const checkbox of screen.queryAllByRole('checkbox', { name: '选择落地' })) {
    expect((checkbox as HTMLInputElement).disabled).toBe(true);
  }
  expect(writes()).toHaveLength(count);
}
function expectOrdinaryCheck(): void {
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(taskReads()).toHaveLength(0);
}

it('hands an explicitly uploaded and confirmed CSV to its real task route without running or resubmitting it', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/sources/' + SOURCE);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await screen.findByRole('heading', { name: '落地合成文件源' });
    const selected = new File(['code\n001\n'], 'receipt.csv', { type: 'text/csv', lastModified: 1 });
    const input = screen.getByLabelText('选择文件') as HTMLInputElement;
    await waitFor(() => expect(input.disabled).toBe(false));
    fireEvent.change(input, { target: { files: [selected] } });
    const upload = screen.getByRole('button', { name: '上传并解析' }) as HTMLButtonElement;
    await waitFor(() => expect(upload.disabled).toBe(false));
    fireEvent.click(upload);
    await ready();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    expect(fake.upload.mock.calls).toHaveLength(1);
    expect(fake.upload.mock.calls[0]?.[1].get('file')).toBe(selected);
    await screen.findByText('uploaded', { exact: true });
    expect(screen.queryByRole('checkbox', { name: '选择落地' })).toBeNull();
    expect(writes()).toHaveLength(0); expect(taskReads()).toHaveLength(0);
    versions[VERSION] = { ...file(), file_name: selected.name, size_bytes: selected.size };
    fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
    await screen.findByText('ready', { exact: true });
    expect(writes()).toHaveLength(0);
    await submit();
    expect(writes()).toEqual([['POST', LAND, { body: {
      sheets: [{ name: 'CSV', table_name: 'receipt_ledger' }], write_mode: 'replace',
    } }]]);
    const link = await screen.findByRole('link', { name: TRACK });
    expect(link.getAttribute('href')).toBe('/app/tasks?job=' + LAND_JOB);
    expect(taskReads()).toHaveLength(0);
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    fireEvent.click(link);
    const detail = await screen.findByRole('dialog', { name: '任务详情' });
    expect(window.location.pathname + window.location.search).toBe('/app/tasks?job=' + LAND_JOB);
    expect(await within(detail).findByText('排队', { exact: true })).toBeTruthy();
    expect(within(detail).getByText(LAND_JOB, { exact: true })).toBeTruthy();
    expect(within(detail).getByText('file_version:' + VERSION, { exact: true })).toBeTruthy();
    expect(taskReads().length).toBeGreaterThanOrEqual(1);
    expect(taskReads().every(([, path]) => path === '/jobs/' + LAND_JOB)).toBe(true);
    expect(currentTask.result).toBeNull();
    currentTask = { ...currentTask, status: 'done', attempts: 1,
      started_at: '2026-12-24T00:00:02Z', finished_at: '2026-12-24T00:00:03Z' };
    versions[VERSION] = { ...versions[VERSION], status: 'ready' };
    fireEvent.click(within(detail).getByRole('button', { name: '刷新真实状态' }));
    expect(await within(detail).findByText('成功', { exact: true })).toBeTruthy();
    const target = within(detail).getByRole('link', { name: '查看目标对象' });
    expect(target.getAttribute('href')).toBe('/app/file-versions/' + VERSION);
    expect(within(detail).queryByRole('link', { name: '查看本表待审建议' })).toBeNull();
    fireEvent.click(target); await ready();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    expect(fake.upload.mock.calls).toHaveLength(1); expect(writes()).toHaveLength(1);
    expect(fake.request.mock.calls.some(([, path]) => path.startsWith('/datasets/'))).toBe(false);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it.each([
  ['missing', {}], ['invalid', { job_id: 'ordinary-untrackable-receipt' }],
  ['previous parsing job reused', { job_id: PREVIOUS }],
] as const)('keeps the same page locked when the acceptance has a %s identifier', async (_name, value) => {
  receipt = value; mount(); await ready(); await submit();
  await screen.findByText(BAD_RECEIPT, { exact: true });
  expectOrdinaryCheck(); expectLocked();
  expect(screen.queryByText(/已提交落地任务/)).toBeNull();
});

it('does not certify a returned job as new when the original parsing job cannot be checked', async () => {
  versions[VERSION] = { ...file(), job_id: null };
  mount(); await ready(); await submit();
  await screen.findByText(BAD_RECEIPT, { exact: true });
  expectOrdinaryCheck(); expectLocked();
  expect(screen.queryByText(/已提交落地任务/)).toBeNull();
});

it('preserves a definite prequeue name conflict for a new explicit corrected confirmation only', async () => {
  postError = new ApiError({ status: 409, code: 'dataset_name_taken', message: '合成目标名已存在' });
  mount(); await ready(); await submit();
  await screen.findByText('dataset_name_taken', { exact: true });
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(screen.queryByText(UNCERTAIN, { exact: true })).toBeNull();
  expect(writes()).toHaveLength(1); expect(taskReads()).toHaveLength(0);
  expect((screen.getByRole('textbox', { name: '逻辑表名 CSV' }) as HTMLInputElement).value).toBe('receipt_ledger');
  postError = null;
  await submit('receipt_ledger_checked');
  const link = await screen.findByRole('link', { name: TRACK });
  expect(link.getAttribute('href')).toBe('/tasks?job=' + LAND_JOB);
  expect(writes()).toHaveLength(2);
  expect(writes()[1]?.[2]?.body).toEqual({
    sheets: [{ name: 'CSV', table_name: 'receipt_ledger_checked' }], write_mode: 'replace',
  });
  expect(taskReads()).toHaveLength(0);
});

it.each([
  ['network outcome not known', () => new Error('Synthetic connection ended after the mock submit')],
  ['post-acceptance forbidden response', () => new ApiError({ status: 403, code: 'forbidden', message: '合成后置读取被拒绝' })],
  ['same code without the definite status', () => new ApiError({ status: 503, code: 'dataset_name_taken', message: '合成状态不能确认入队前拒绝' })],
  ['same status with another code', () => new ApiError({ status: 409, code: 'version_conflict', message: '合成结果不明确' })],
] as const)('does not reopen landing after %s', async (_name, makeError) => {
  postError = makeError(); mount(); await ready(); await submit();
  await screen.findByText(UNCERTAIN, { exact: true });
  expectOrdinaryCheck(); expectLocked();
  expect(screen.queryByText(/已提交落地任务/)).toBeNull();
});

it('does not lose the accepted lock or invent a task deep link when its fresh metadata read fails', async () => {
  mount(); await ready(); holdNextFile = true; await submit();
  await waitFor(() => expect(heldFile).not.toBeNull());
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  const pending = heldFile;
  if (pending === null) throw new Error('Expected an owned delayed file metadata response');
  await act(async () => { pending.reject(new ApiError({ status: 503, code: 'service_unavailable', message: '合成文件读取暂不可用' })); await pending.promise.catch(() => undefined); });
  await screen.findByText('service_unavailable', { exact: true });
  expectOrdinaryCheck(); expectLocked();
});

it('does not use another source or later return to the original source to reopen the submitted selection', async () => {
  mount(); await ready(); holdNextFile = true; await submit();
  await waitFor(() => expect(heldFile).not.toBeNull());
  const pending = heldFile;
  if (pending === null) throw new Error('Expected a delayed current-version response');
  const contradictory = { ...file(), source_id: OTHER_SOURCE, job_id: LAND_JOB, status: 'ready',
    file_name: 'unmatched-source.csv', sheets: [{ name: 'Unmatched source sheet', selected: true, hidden: false,
      rows: 1, cols: 1, columns: [{ name: 'unmatched_col', type: 'string' }] }] };
  await act(async () => { pending.resolve(contradictory); await pending.promise; });
  await screen.findByText('返回的文件版本或来源与本次落地提交不一致。请刷新核对，请勿重复提交。', { exact: true });
  expect(screen.queryByRole('link', { name: '返回数据源' })).toBeNull();
  expect(screen.queryByText(new RegExp(LAND_JOB))).toBeNull();
  expect(screen.queryByText('Unmatched source sheet', { exact: true })).toBeNull();
  expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === '/sources/' + OTHER_SOURCE)).toBe(false);
  expectOrdinaryCheck(); expectLocked();
  versions[VERSION] = file();
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
  await ready();
  await waitFor(() => expect(screen.getByRole('link', { name: '返回数据源' }).getAttribute('href')).toBe('/sources/' + SOURCE));
  expectOrdinaryCheck(); expectLocked();
  expect(screen.queryByRole('dialog', { name: '确认工作表落地' })).toBeNull();
  expect(screen.queryByText(new RegExp(LAND_JOB))).toBeNull();
});

it('waits for an explicitly refreshed matching job instead of trusting the bare receipt or old metadata', async () => {
  mount(); await ready(); holdNextFile = true; await submit();
  await waitFor(() => expect(heldFile).not.toBeNull());
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(taskReads()).toHaveLength(0);
  const pending = heldFile;
  if (pending === null) throw new Error('Expected a delayed file metadata response');
  await act(async () => { pending.resolve(file()); await pending.promise; });
  expectOrdinaryCheck(); expectLocked();
  versions[VERSION] = { ...file(), job_id: LAND_JOB };
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
  const link = await screen.findByRole('link', { name: TRACK });
  expect(link.getAttribute('href')).toBe('/tasks?job=' + LAND_JOB);
  expect(writes()).toHaveLength(1); expect(taskReads()).toHaveLength(0);
});

it('ignores a delayed acceptance after leaving for another file version', async () => {
  holdPost = deferred<unknown>(); mount(); await ready(); await submit();
  fireEvent.click(screen.getByRole('link', { name: '另一合成文件版本' })); await ready(OTHER_VERSION);
  const pending = holdPost;
  if (pending === null) throw new Error('Expected a pending mock acceptance');
  await act(async () => { pending.resolve({ job_id: LAND_JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(screen.queryByText(new RegExp(LAND_JOB))).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  expect(writes()).toHaveLength(1); expect(taskReads()).toHaveLength(0);
  expect(screen.getByTestId('receipt-location').textContent).toBe('/file-versions/' + OTHER_VERSION);
});

it('ignores a delayed acceptance after the current user identity changes', async () => {
  holdPost = deferred<unknown>(); mount(); await ready(); await submit();
  me = { ...me, user: { ...me.user, id: OTHER_USER } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(screen.getByTestId('receipt-user').textContent).toBe(OTHER_USER));
  const pending = holdPost;
  if (pending === null) throw new Error('Expected a pending mock acceptance');
  await act(async () => { pending.resolve({ job_id: LAND_JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: TRACK })).toBeNull();
  expect(screen.queryByText(new RegExp(LAND_JOB))).toBeNull();
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  expect(writes()).toHaveLength(1); expect(taskReads()).toHaveLength(0);
});
