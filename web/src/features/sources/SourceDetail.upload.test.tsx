import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
import { SourceDetail } from './SourceDetail';
import type { Source } from './types';

type FileResponse = components['schemas']['FileVersionResponse'];
type Deferred<T> = {
  promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void;
};
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  upload: vi.fn<(path: string, body: FormData, signal?: AbortSignal) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request, uploadForm: fake.upload,
}));

const A = '00000000-0000-4000-8000-000000000a01';
const B = '00000000-0000-4000-8000-000000000a02';
const VERSION = '00000000-0000-4000-8000-000000000a03';
const JOB = '00000000-0000-4000-8000-000000000a04';
const USER = '00000000-0000-4000-8000-000000000a05';
const TENANT = '00000000-0000-4000-8000-000000000a06';
const OTHER_USER = '00000000-0000-4000-8000-000000000a07';
const OTHER_TENANT = '00000000-0000-4000-8000-000000000a08';
const UPLOAD = '上传并解析';
const UNCERTAIN = '无法确认上传是否已受理，请先到任务中心核对，请勿重复上传。';
const TOO_LARGE = '文件过大，请重新选择文件。';

function member(): Me {
  return {
    user: { id: USER, name: '上传合成成员', email: 'upload@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '上传合成机构' },
    features: ['df.source.manage'],
    deployment: {
      mode: 'single', tier: 1, worker: true, phase_features: [],
      lake_enabled: false, push_enabled: false, proxy_enabled: false,
    },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: {
      sql: { max_rows: 10000, timeout_seconds: 30 },
      web: { max_rows: 10000, timeout_seconds: 30 },
      export: { max_rows: 1000000, timeout_seconds: 300 },
    },
    zens: { web_url: '' },
    session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function source(id = A, patch: Partial<Source> = {}): Source {
  return {
    id, key: id === A ? 'synthetic_a' : 'synthetic_b',
    name: id === A ? '文件源甲' : '文件源乙',
    type: 'file', description: '无个人信息的普通测试数据源', config: {},
    config_redacted: false, credentials: {}, allow_actions: false,
    max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: {
      status: 'ok', category: 'ok', checked_at: null,
      config_version_tested: 1, needs_retest: false,
    },
    discovery: { status: 'stale', discovered_at: null, last_seq: null, truncated: false },
    config_version: 1, owner: { id: USER, name: '上传合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'], ...patch,
  };
}
function acceptedFile(): FileResponse {
  return {
    id: VERSION, source_id: acceptedSource, file_name: acceptedName,
    size_bytes: acceptedSize, sha256: '0'.repeat(64), format: null,
    encoding: '', encoding_confidence: null, options: {}, sheets: [],
    status: 'uploaded', error_code: '', error_details: null, job_id: JOB,
    original_deleted_at: null, created_at: '2026-12-24T00:00:00Z', parsed_at: null,
  };
}
function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function tinyFile(name = 'synthetic.csv'): File {
  return new File(['code\n001\n'], name, {
    type: name.endsWith('.xlsx') ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'text/csv',
    lastModified: 1,
  });
}
let me: Me;
let sources: Map<string, Source>;
let reply: unknown;
let acceptedSource: string;
let acceptedName: string;
let acceptedSize: number;
let pending: Deferred<unknown> | null;
let failure: unknown;
let unexpected: string[];

function isAllowedGet(path: string): boolean {
  return path === '/me' || path === '/jobs?mine=true&status=running&limit=1' ||
    path === '/notifications?unread=true&limit=1' ||
    path === '/sources?limit=20&offset=0&sort=name' ||
    path === '/sources/' + A || path === '/sources/' + B ||
    path === '/file-versions/' + VERSION;
}
function uploadCalls(): typeof fake.upload.mock.calls { return fake.upload.mock.calls; }
beforeEach(() => {
  me = member(); sources = new Map([[A, source(A)], [B, source(B)]]);
  reply = { file_version_id: VERSION, job_id: JOB }; acceptedSource = A; acceptedName = 'synthetic.csv'; acceptedSize = 9; pending = null; failure = null; unexpected = [];
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method !== 'GET' || !isAllowedGet(path)) {
      unexpected.push(method + ' ' + path);
      throw new Error('Request outside the fixed ordinary upload handoff fixture');
    }
    if (path === '/me') return structuredClone(me);
    if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
    if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
    if (path === '/sources?limit=20&offset=0&sort=name') {
      return { items: [structuredClone(source(A)), structuredClone(source(B))], total: 2 };
    }
    if (path === '/file-versions/' + VERSION) return acceptedFile();
    const value = sources.get(path.slice('/sources/'.length));
    if (value !== undefined) return structuredClone(value);
    throw new Error('Missing ordinary source fixture');
  });
  fake.upload.mockReset().mockImplementation(async (path, body) => {
    if (path !== '/sources/' + A + '/files' && path !== '/sources/' + B + '/files') {
      unexpected.push('UPLOAD ' + path);
      throw new Error('Upload outside the two fixed fictional sources');
    }
    const selected = body.get('file');
    if (!(selected instanceof File)) throw new Error('Expected the selected synthetic file');
    acceptedName = selected.name; acceptedSize = selected.size;
    acceptedSource = path === '/sources/' + A + '/files' ? A : B;
    if (failure !== null) throw failure;
    if (pending !== null) return pending.promise;
    return structuredClone(reply);
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && isAllowedGet(path))).toBe(true);
  for (const [path, body] of uploadCalls()) {
    expect(['/sources/' + A + '/files', '/sources/' + B + '/files']).toContain(path);
    expect(body instanceof FormData).toBe(true);
    expect([...body.keys()]).toEqual(['file', 'options']);
    expect(body.get('options')).toBe('{}');
    const file = body.get('file');
    expect(file instanceof File).toBe(true);
    if (!(file instanceof File)) throw new Error('Expected the synthetic multipart file');
    expect(file.size).toBeLessThanOrEqual(32);
  }
  vi.unstubAllGlobals();
});

function Tools(): ReactElement {
  const location = useLocation();
  const { me: current, refresh } = useSession();
  return <>
    <output data-testid="upload-location">{location.pathname + location.search}</output>
    <output data-testid="upload-identity">{current.tenant.id + '/' + current.user.id}</output>
    <output data-testid="upload-worker">{current.deployment.worker ? 'worker' : 'no-worker'}</output>
    <Link to={'/sources/' + A}>合成原来源</Link>
    <Link to={'/sources/' + B}>合成另一来源</Link>
    <button onClick={() => { void refresh(); }}>刷新合成会话</button>
  </>;
}
function mount(): void {
  render(<MemoryRouter initialEntries={['/sources/' + A]}><SessionProvider><Tools /><Routes>
    <Route path="/sources/:id" element={<SourceDetail />} />
    <Route path="/file-versions/:id" element={<FileVersion />} />
  </Routes></SessionProvider></MemoryRouter>);
}
async function ready(id = A): Promise<void> {
  await screen.findByRole('heading', { name: id === A ? '文件源甲' : '文件源乙' });
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}
function input(): HTMLInputElement {
  return screen.getByLabelText('选择文件') as HTMLInputElement;
}
function uploadButton(): HTMLButtonElement {
  return screen.getByRole('button', { name: UPLOAD }) as HTMLButtonElement;
}
function choose(file = tinyFile()): File {
  fireEvent.change(input(), { target: { files: [file] } });
  return file;
}
function currentPath(): string {
  return screen.getByTestId('upload-location').textContent ?? '';
}
async function settle(value: unknown): Promise<void> {
  const held = pending;
  if (held === null) throw new Error('Expected one synthetic pending upload');
  await act(async () => {
    held.resolve(value);
    await held.promise; await Promise.resolve(); await Promise.resolve();
  });
}
async function expectUncertain(): Promise<void> {
  await screen.findByText(UNCERTAIN, { exact: true });
  expect(screen.getByRole('link', { name: '到任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(uploadButton().disabled).toBe(true);
  expect(screen.queryByText(TOO_LARGE, { exact: true })).toBeNull();
  fireEvent.click(uploadButton());
  expect(uploadCalls()).toHaveLength(1);
  expect(currentPath()).toBe('/sources/' + A);
}

it('keeps B and its newly chosen file after leaving A through the real source list while A awaits a receipt', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/sources/' + A);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready(); const first = choose(tinyFile('source-a.csv')); pending = deferred<unknown>();
    fireEvent.click(uploadButton());
    await waitFor(() => expect(uploadCalls()).toHaveLength(1));
    expect(uploadCalls()[0]?.[0]).toBe('/sources/' + A + '/files');
    expect(uploadCalls()[0]?.[1].get('file')).toBe(first);
    fireEvent.click(screen.getByRole('link', { name: /^数据源$/ }));
    await screen.findByRole('heading', { name: /^数据源$/ });
    fireEvent.click(await screen.findByRole('link', { name: /文件源乙/ }));
    await ready(B);
    const second = choose(tinyFile('source-b.csv'));
    expect(uploadButton().disabled).toBe(false);
    await settle({ file_version_id: VERSION, job_id: JOB });
    expect(window.location.pathname).toBe('/app/sources/' + B);
    expect(input().files?.[0]).toBe(second);
    expect(uploadButton().disabled).toBe(false);
    expect(uploadCalls()).toHaveLength(1);
    expect(fake.request.mock.calls.some(([, path]) => path === '/file-versions/' + VERSION)).toBe(false);
    expect(screen.queryByText(UNCERTAIN, { exact: true })).toBeNull();
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('submits one original multipart request and enters the actual uploaded file route only after a valid UUID pair', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/sources/' + A);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready(); const selected = choose(); pending = deferred<unknown>();
    expect(uploadCalls()).toHaveLength(0);
    fireEvent.click(uploadButton());
    await waitFor(() => expect(uploadCalls()).toHaveLength(1));
    expect(uploadCalls()[0]?.[0]).toBe('/sources/' + A + '/files');
    expect(uploadCalls()[0]?.[1].get('file')).toBe(selected);
    expect(window.location.pathname).toBe('/app/sources/' + A);
    await settle({ file_version_id: VERSION, job_id: JOB });
    await screen.findByText(selected.name, { exact: true });
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    expect(screen.getByText('uploaded', { exact: true })).toBeTruthy();
    expect(screen.queryByText('解析已完成', { exact: true })).toBeNull();
    expect(uploadCalls()).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('starts only one multipart request for a double click and does not resend while awaiting the same receipt', async () => {
  mount(); await ready(); choose(); pending = deferred<unknown>();
  const button = uploadButton();
  act(() => { fireEvent.click(button); fireEvent.click(button); });
  await waitFor(() => expect(uploadCalls()).toHaveLength(1));
  expect(button.disabled).toBe(true);
  expect(input().disabled).toBe(true);
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  expect(uploadCalls()).toHaveLength(1);
  await settle({ file_version_id: VERSION, job_id: JOB });
  await screen.findByText('synthetic.csv', { exact: true });
  expect(uploadCalls()).toHaveLength(1);
});

it('clears a selected file on a same-component source parameter change instead of uploading it for B', async () => {
  mount(); await ready(); choose(tinyFile('only-a.csv'));
  expect(uploadButton().disabled).toBe(false);
  fireEvent.click(screen.getByRole('link', { name: '合成另一来源' }));
  await ready(B);
  expect(uploadButton().disabled).toBe(true);
  expect(input().files?.length ?? 0).toBe(0);
  fireEvent.click(uploadButton());
  expect(uploadCalls()).toHaveLength(0);
  const selected = choose(tinyFile('only-b.csv')); pending = deferred<unknown>();
  fireEvent.click(uploadButton());
  await waitFor(() => expect(uploadCalls()).toHaveLength(1));
  expect(uploadCalls()[0]?.[0]).toBe('/sources/' + B + '/files');
  expect(uploadCalls()[0]?.[1].get('file')).toBe(selected);
  await settle({ file_version_id: VERSION, job_id: JOB });
});

it('does not let a late A receipt navigate or clear B when only the route parameter changes', async () => {
  mount(); await ready(); choose(tinyFile('pending-a.csv')); pending = deferred<unknown>();
  fireEvent.click(uploadButton());
  await waitFor(() => expect(uploadCalls()).toHaveLength(1));
  fireEvent.click(screen.getByRole('link', { name: '合成另一来源' }));
  await ready(B);
  const selected = choose(tinyFile('pending-b.csv'));
  await settle({ file_version_id: VERSION, job_id: JOB });
  expect(currentPath()).toBe('/sources/' + B);
  expect(input().files?.[0]).toBe(selected);
  expect(uploadButton().disabled).toBe(false);
  expect(uploadCalls()).toHaveLength(1);
  expect(fake.request.mock.calls.some(([, path]) => path === '/file-versions/' + VERSION)).toBe(false);
});

it.each(['user', 'tenant'] as const)(
  'discards a late upload receipt after the current %s changes without transferring the selected file',
  async subject => {
    mount(); await ready(); choose(tinyFile('previous-session.csv')); pending = deferred<unknown>();
    fireEvent.click(uploadButton());
    await waitFor(() => expect(uploadCalls()).toHaveLength(1));
    me = subject === 'user' ? { ...me, user: { ...me.user, id: OTHER_USER } } :
      { ...me, tenant: { ...me.tenant, id: OTHER_TENANT } };
    fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
    await waitFor(() => expect(screen.getByTestId('upload-identity').textContent).toBe(me.tenant.id + '/' + me.user.id));
    await ready();
    expect(uploadButton().disabled).toBe(true);
    expect(input().files?.length ?? 0).toBe(0);
    const selected = choose(tinyFile('current-session.csv'));
    await settle({ file_version_id: VERSION, job_id: JOB });
    expect(currentPath()).toBe('/sources/' + A);
    expect(input().files?.[0]).toBe(selected);
    expect(uploadButton().disabled).toBe(false);
    expect(uploadCalls()).toHaveLength(1);
    expect(fake.request.mock.calls.some(([, path]) => path === '/file-versions/' + VERSION)).toBe(false);
  },
);

it('retains the normal draft-source XLSX multipart path with the same empty options object', async () => {
  sources.set(A, source(A, { lifecycle: 'draft' }));
  mount(); await ready();
  const selected = choose(tinyFile('ordinary.xlsx')); pending = deferred<unknown>();
  fireEvent.click(uploadButton());
  await waitFor(() => expect(uploadCalls()).toHaveLength(1));
  expect(uploadCalls()[0]?.[0]).toBe('/sources/' + A + '/files');
  expect(uploadCalls()[0]?.[1].get('file')).toBe(selected);
  expect(uploadCalls()[0]?.[1].get('options')).toBe('{}');
  await settle({ file_version_id: VERSION, job_id: JOB });
  await screen.findByText(selected.name, { exact: true });
});

it.each([
  ['missing job', { file_version_id: VERSION }],
  ['invalid job', { file_version_id: VERSION, job_id: 'not-a-task' }],
  ['invalid version', { file_version_id: 'not-a-version', job_id: JOB }],
] as const)('does not guess a destination or retry after a successful response with %s', async (_label, value) => {
  reply = value;
  mount(); await ready(); choose(); fireEvent.click(uploadButton());
  await expectUncertain();
  expect(fake.request.mock.calls.some(([, path]) => path.startsWith('/file-versions/'))).toBe(false);
});

it.each([
  ['network uncertainty', new TypeError('Synthetic connection ended after submission')],
  ['post-commit forbidden', new ApiError({ status: 403, code: 'permission_denied', message: 'Synthetic post-commit detail failure' })],
  ['post-commit not found', new ApiError({ status: 404, code: 'file_version_not_found', message: 'Synthetic post-commit detail failure' })],
] as const)('requires manual task verification rather than claiming rejection after %s', async (_label, error) => {
  failure = error;
  mount(); await ready(); choose(); fireEvent.click(uploadButton());
  await expectUncertain();
  expect(screen.queryByText('Synthetic post-commit detail failure', { exact: true })).toBeNull();
  expect(screen.queryByText('Synthetic connection ended after submission', { exact: true })).toBeNull();
  expect(fake.request.mock.calls.some(([, path]) => path.startsWith('/file-versions/'))).toBe(false);
});

it('allows a fresh manual choice only after the specifically known pre-submission file-too-large refusal', async () => {
  failure = new ApiError({ status: 413, code: 'file_too_large', message: 'Synthetic size refusal' });
  mount(); await ready(); choose(tinyFile('first.csv')); fireEvent.click(uploadButton());
  await screen.findByText(TOO_LARGE, { exact: true });
  expect(uploadCalls()).toHaveLength(1);
  expect(uploadButton().disabled).toBe(true);
  expect(screen.queryByText(UNCERTAIN, { exact: true })).toBeNull();
  failure = null;
  const selected = choose(tinyFile('new-choice.csv')); pending = deferred<unknown>();
  expect(uploadButton().disabled).toBe(false);
  expect(uploadCalls()).toHaveLength(1);
  fireEvent.click(uploadButton());
  await waitFor(() => expect(uploadCalls()).toHaveLength(2));
  expect(uploadCalls()[1]?.[1].get('file')).toBe(selected);
  await settle({ file_version_id: VERSION, job_id: JOB });
  await screen.findByText(selected.name, { exact: true });
});

it('keeps existing worker, tier, identity and effective source-management preconditions before any upload', async () => {
  const cases: Array<{ name: string; session: Me; row: Source }> = [
    { name: 'no worker', session: { ...member(), deployment: { ...member().deployment, worker: false } }, row: source() },
    { name: 'not tier one', session: { ...member(), deployment: { ...member().deployment, tier: 2 } }, row: source() },
    { name: 'no source-management feature', session: { ...member(), features: [] }, row: source() },
    { name: 'discover only', session: member(), row: source(A, { my_actions: ['discover'] }) },
    { name: 'disabled source', session: member(), row: source(A, { lifecycle: 'disabled' }) },
    { name: 'missing current identity', session: { ...member(), tenant: { ...member().tenant, id: '' }, user: { ...member().user, id: '' } }, row: source() },
    { name: 'malformed current user id', session: { ...member(), user: { ...member().user, id: 'not-a-user-uuid' } }, row: source() },
    { name: 'malformed current tenant id', session: { ...member(), tenant: { ...member().tenant, id: 'not-a-tenant-uuid' } }, row: source() },
    { name: 'different returned source id', session: member(), row: source(A, { id: B }) },
  ];
  for (const item of cases) {
    me = item.session; sources.set(A, item.row);
    mount();
    try {
      await ready();
      if (!item.session.deployment.worker) {
        expect(screen.getByText('上传文件需要部署 df-worker，请联系部署人员。', { exact: true })).toBeTruthy();
        expect(screen.queryByLabelText('选择文件')).toBeNull();
        expect(screen.queryByRole('button', { name: UPLOAD })).toBeNull();
      }
      const fileInput = screen.queryByLabelText('选择文件') as HTMLInputElement | null;
      if (fileInput !== null && !fileInput.disabled) fireEvent.change(fileInput, { target: { files: [tinyFile()] } });
      const button = screen.queryByRole('button', { name: UPLOAD }) as HTMLButtonElement | null;
      expect(button === null || button.disabled, item.name).toBe(true);
      if (button !== null) fireEvent.click(button);
      expect(uploadCalls(), item.name).toHaveLength(0);
    } finally {
      cleanup();
    }
  }
});

it('requires a new explicit file choice after upload eligibility becomes unavailable and then returns', async () => {
  mount(); await ready(); choose(tinyFile('before-worker-change.csv'));
  expect(uploadButton().disabled).toBe(false);
  expect(uploadCalls()).toHaveLength(0);
  me = { ...me, deployment: { ...me.deployment, worker: false } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(screen.getByTestId('upload-worker').textContent).toBe('no-worker'));
  expect(screen.queryByLabelText('选择文件')).toBeNull();
  expect(screen.queryByRole('button', { name: UPLOAD })).toBeNull();
  expect(uploadCalls()).toHaveLength(0);
  me = { ...me, deployment: { ...me.deployment, worker: true } };
  fireEvent.click(screen.getByRole('button', { name: '刷新合成会话' }));
  await waitFor(() => expect(screen.getByTestId('upload-worker').textContent).toBe('worker'));
  await waitFor(() => expect(uploadButton().disabled).toBe(true));
  expect(input().files?.length ?? 0).toBe(0);
  expect(uploadCalls()).toHaveLength(0);
  choose(tinyFile('after-worker-change.csv'));
  expect(uploadButton().disabled).toBe(false);
  expect(uploadCalls()).toHaveLength(0);
});
