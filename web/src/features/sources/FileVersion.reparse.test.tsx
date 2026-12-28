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

const VERSION = '00000000-0000-4000-8000-000000000701';
const OTHER = '00000000-0000-4000-8000-000000000702';
const SOURCE = '00000000-0000-4000-8000-000000000703';
const JOB = '00000000-0000-4000-8000-000000000704';
const OLD_JOB = '00000000-0000-4000-8000-000000000705';
const REPARSE = '/file-versions/' + VERSION + '/reparse';
const FILE_PATH = '/file-versions/' + VERSION;
function member(): Me {
  return {
    user: { id: '00000000-0000-4000-8000-000000000710', name: '合成成员', email: 'reparse@example.invalid', identity: 'member' },
    tenant: { id: '00000000-0000-4000-8000-000000000711', name: '合成机构' },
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
    config_version: 1, owner: { id: '00000000-0000-4000-8000-000000000712', name: '合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}

function stored(): Record<string, unknown> {
  return { encoding: null, delimiter: 'auto', skip_rows: 7, header: false, format_hint: null, sheets: [] };
}
function file(id = VERSION): FileResponse {
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'synthetic.csv' : 'other-synthetic.csv',
    size_bytes: 43, sha256: '0'.repeat(64), format: 'csv', encoding: 'utf-8',
    encoding_confidence: 1, options: stored(), status: 'ready', error_code: '', error_details: null,
    job_id: OLD_JOB, original_deleted_at: null, created_at: '2026-12-24T00:00:00Z',
    parsed_at: '2026-12-24T00:00:01Z',
    sheets: [{ name: 'CSV', hidden: false, selected: true, rows: 2, cols: 1,
      columns: [{ name: 'old_value', type: 'string' }] }],
  };
}
function fresh(id = VERSION, jobId = JOB): FileResponse {
  return { ...file(id), job_id: jobId, encoding: 'gb18030', options: {
    ...stored(), encoding: 'gb18030', delimiter: ';',
  }, parsed_at: '2026-12-24T00:01:00Z', sheets: [
    { name: 'CSV', hidden: false, selected: true, rows: 3, cols: 1, columns: [{ name: 'fresh_value', type: 'integer' }] },
  ] };
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
let me: Me;
let versions: Record<string, FileResponse>;
let currentSource: Source;
let holdNext: boolean;
let held: ReturnType<typeof deferred<FileResponse>> | null;
let holdPost: ReturnType<typeof deferred<{ job_id: unknown } | null>> | null;
let postReceipt: { job_id: unknown } | null;
let postError: unknown;
let unexpected: string[];
let navigateTo: ((path: string) => void) | null;
let refreshSession: (() => Promise<void>) | null;

function writes(): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
function fileReads(): string[] {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/file-versions/')).map(([, path]) => path);
}
beforeEach(() => {
  me = member(); versions = { [VERSION]: file(), [OTHER]: file(OTHER) }; currentSource = source();
  holdNext = false; held = null; holdPost = null; postError = null; postReceipt = { job_id: JOB }; unexpected = []; navigateTo = null; refreshSession = null;
  fake.request.mockReset().mockImplementation(async (method, path, options) => {
    if (method === 'GET') {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/sources/' + SOURCE) return structuredClone(currentSource);
      if (path === '/sources/00000000-0000-4000-8000-000000000799') return { ...structuredClone(currentSource), id: '00000000-0000-4000-8000-000000000799' };
      const match = /^\/file-versions\/([0-9a-f-]+)$/.exec(path);
      const value = match?.[1] ? versions[match[1]] : undefined;
      if (value) {
        if (holdNext) { holdNext = false; held = deferred<FileResponse>(); return held.promise; }
        return structuredClone(value);
      }
    }
    if (method === 'POST' && (path === REPARSE || path === '/file-versions/' + OTHER + '/reparse')) {
      if (postError) throw postError;
      const receipt = holdPost ? await holdPost.promise : structuredClone(postReceipt);
      const id = path === REPARSE ? VERSION : OTHER;
      const old = versions[id];
      const body = options?.body;
      if (old && record(body) && record(body.options)) {
        const next = body.options;
        versions[id] = { ...old, status: 'uploaded', error_code: '', error_details: null,
          job_id: typeof receipt?.job_id === 'string' ? receipt.job_id : null,
          options: { encoding: next.encoding === 'auto' ? null : next.encoding, delimiter: next.delimiter,
            skip_rows: next.skip_rows, header: next.header, format_hint: next.format, sheets: next.sheets },
        };
      }
      return receipt;
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Unexpected request outside this owned synthetic CSV-reparse scenario');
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
    path === REPARSE || path === '/file-versions/' + OTHER + '/reparse'
  ))).toBe(true);
  vi.unstubAllGlobals();
});
function Tools(): ReactElement {
  const navigate = useNavigate();
  const { refresh } = useSession();
  useEffect(() => {
    navigateTo = path => { void navigate(path); };
    refreshSession = refresh;
    return () => { navigateTo = null; refreshSession = null; };
  }, [navigate, refresh]);
  return <output>合成文件版本路由</output>;
}
async function changeVersion(id: string): Promise<void> {
  const navigate = navigateTo;
  if (!navigate) throw new Error('Missing the owned route navigation harness');
  await act(async () => { navigate('/file-versions/' + id); });
}
async function changeSession(): Promise<void> {
  const refresh = refreshSession;
  if (!refresh) throw new Error('Missing the normal synthetic session harness');
  await act(async () => { await refresh(); });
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
async function edit(): Promise<HTMLElement> {
  const button = await screen.findByRole('button', { name: '修改解析选项' });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(button);
  return await screen.findByRole('dialog', { name: '修改 CSV 解析选项' });
}
async function review(encoding = 'gb18030', delimiter = ';'): Promise<HTMLElement> {
  const dialog = await edit();
  fireEvent.change(within(dialog).getByRole('combobox', { name: 'CSV 编码' }), { target: { value: encoding } });
  fireEvent.change(within(dialog).getByRole('combobox', { name: 'CSV 分隔符' }), { target: { value: delimiter } });
  fireEvent.click(within(dialog).getByRole('button', { name: '核对修改' }));
  return await screen.findByRole('dialog', { name: '确认重新解析' });
}
function confirm(dialog: HTMLElement): void {
  fireEvent.click(within(dialog).getByRole('button', { name: '确认重新解析' }));
}
function refreshFile(): void {
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
}
function noReparseWrite(): void {
  for (const button of screen.queryAllByRole('button', { name: /^(修改解析选项|核对修改|确认重新解析)$/ })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  expect(writes()).toHaveLength(0);
}
function noLanding(): void {
  for (const button of screen.queryAllByRole('button', { name: /^(预览落地|确认落地|确认提交)$/ })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  for (const checkbox of screen.queryAllByRole('checkbox', { name: '选择落地' })) {
    expect((checkbox as HTMLInputElement).disabled).toBe(true);
  }
}
async function accepted(dialog: HTMLElement): Promise<void> {
  confirm(dialog);
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByRole('link', { name: '在任务中心查看重新解析进度' });
  await ready();
}
async function refreshed(value: FileResponse): Promise<void> {
  versions[VERSION] = value;
  const before = fileReads().length;
  refreshFile();
  await waitFor(() => expect(fileReads()).toHaveLength(before + 1));
  await ready();
}

it('uses the production route to preserve all six stored options, confirm once and manually view only the matching new preview', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    const dialog = await review();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    expect(within(dialog).getAllByText(/gb18030/).length).toBeGreaterThan(0);
    expect(writes()).toHaveLength(0);
    await accepted(dialog);
    expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
      encoding: 'gb18030', delimiter: ';', skip_rows: 7, header: false, format: null, sheets: [],
    } } }]]);
    expect(screen.getByRole('link', { name: '在任务中心查看重新解析进度' }).getAttribute('href')).toBe('/app/tasks?job=' + JOB);
    expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
    expect(screen.queryByText('重新解析已完成', { exact: true })).toBeNull();
    noLanding();
    await refreshed(fresh());
    const show = await screen.findByRole('button', { name: '查看本次预览' });
    expect(screen.queryByText('fresh_value · integer', { exact: true })).toBeNull();
    fireEvent.click(show);
    await screen.findByText('fresh_value · integer', { exact: true });
    expect(screen.getByText('编码：gb18030', { exact: true })).toBeTruthy();
    expect(screen.queryByText('old_value · string', { exact: true })).toBeNull();
    expect(screen.getAllByRole('checkbox', { name: '选择落地' }).every(box => !(box as HTMLInputElement).checked)).toBe(true);
    expect(writes()).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('starts from stored null encoding rather than the detected preview and forbids a no-change submission', async () => {
  mount(); await ready();
  const dialog = await edit();
  expect((within(dialog).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('auto');
  expect((within(dialog).getByRole('combobox', { name: 'CSV 分隔符' }) as HTMLSelectElement).value).toBe('auto');
  expect((within(dialog).getByRole('button', { name: '核对修改' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(within(dialog).getByRole('button', { name: '核对修改' }));
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it('changes only delimiter while preserving stored auto encoding, null format and non-default header and skipped rows', async () => {
  mount(); await ready();
  await accepted(await review('auto', '|'));
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'auto', delimiter: '|', skip_rows: 7, header: false, format: null, sheets: [],
  } } }]]);
});

it('changes only encoding while retaining explicit CSV format and the unchanged tab delimiter', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), encoding: 'utf-16-le', delimiter: '\t', format_hint: 'csv' } };
  mount(); await ready();
  await accepted(await review('utf-8-sig', '\t'));
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'utf-8-sig', delimiter: '\t', skip_rows: 7, header: false, format: 'csv', sheets: [],
  } } }]]);
});

it('keeps a cancelled edit read-only and leaves the original preview and saved options untouched', async () => {
  const before = structuredClone(versions[VERSION]);
  mount(); await ready(); const dialog = await edit();
  fireEvent.change(within(dialog).getByRole('combobox', { name: 'CSV 编码' }), { target: { value: 'big5' } });
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '修改 CSV 解析选项' })).toBeNull());
  expect(screen.getByText('old_value · string', { exact: true })).toBeTruthy();
  expect(versions[VERSION]).toEqual(before);
  expect(writes()).toHaveLength(0);
});

it('does not submit a cancelled confirmation or replay its edited draft on the next edit', async () => {
  mount(); await ready(); const dialog = await review('big5', '|');
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull());
  const next = await edit();
  expect((within(next).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('auto');
  expect((within(next).getByRole('combobox', { name: 'CSV 分隔符' }) as HTMLSelectElement).value).toBe('auto');
  expect(writes()).toHaveLength(0);
});

it('requires the user to clear an existing landing mapping instead of silently discarding it during reparse editing', async () => {
  mount(); await ready();
  const row = screen.getByText('CSV', { exact: true }).closest('li, .ant-list-item');
  if (!(row instanceof HTMLElement)) throw new Error('Missing returned CSV row');
  const box = within(row).getByRole('checkbox', { name: '选择落地' });
  await waitFor(() => expect((box as HTMLInputElement).disabled).toBe(false));
  fireEvent.click(box);
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 CSV' }), { target: { value: 'ledger' } });
  expect((screen.getByRole('textbox', { name: '逻辑表名 CSV' }) as HTMLInputElement).value).toBe('ledger');
  expect(screen.queryByRole('dialog', { name: '修改 CSV 解析选项' })).toBeNull();
  const entry = screen.getByRole('button', { name: '修改解析选项' }) as HTMLButtonElement;
  if (!entry.disabled) fireEvent.click(entry);
  expect((screen.getByRole('textbox', { name: '逻辑表名 CSV' }) as HTMLInputElement).value).toBe('ledger');
  expect(screen.queryByRole('dialog', { name: '修改 CSV 解析选项' })).toBeNull();
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: '清除落地草稿' }));
  expect(screen.queryByRole('textbox', { name: '逻辑表名 CSV' })).toBeNull();
  await edit(); noLanding(); expect(writes()).toHaveLength(0);
});

it('closes the confirmation and freezes editing while a same-path refresh waits for its new metadata', async () => {
  mount(); await ready(); const dialog = await review();
  const before = fileReads().length;
  holdNext = true;
  fireEvent.click(within(dialog).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(held).not.toBeNull());
  expect(fileReads()).toHaveLength(before + 1);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  noReparseWrite(); noLanding();
  const pending = held;
  if (!pending) throw new Error('Expected an owned delayed file metadata response');
  const value = { ...file(), options: { ...stored(), encoding: 'big5', delimiter: ';' } };
  versions[VERSION] = value;
  await act(async () => { pending.resolve(structuredClone(value)); await pending.promise; });
  await ready(); const current = await edit();
  expect((within(current).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('big5');
  expect((within(current).getByRole('combobox', { name: 'CSV 分隔符' }) as HTMLSelectElement).value).toBe(';');
  expect(writes()).toHaveLength(0);
});

it('does not show retained old columns as a new preview while the accepted task is merely uploaded', async () => {
  mount(); await ready(); await accepted(await review());
  await ready();
  expect(versions[VERSION]?.status).toBe('uploaded');
  expect(screen.queryByText('old_value · string', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(screen.queryByText('重新解析已完成', { exact: true })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

it.each(['wrong task', 'different options', 'different source', 'different format'] as const)(
  'does not promote stale fields to this task preview for %s',
  async scenario => {
    mount(); await ready(); await accepted(await review());
    let value = fresh();
    if (scenario === 'wrong task') value = { ...value, job_id: OLD_JOB };
    if (scenario === 'different options') value = { ...value, options: { ...value.options, header: true } };
    if (scenario === 'different source') value = { ...value, source_id: '00000000-0000-4000-8000-000000000799' };
    if (scenario === 'different format') value = { ...value, format: 'xlsx' };
    await refreshed(value);
    expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
    noLanding(); expect(writes()).toHaveLength(1);
  },
);

it('does not enable a matching new preview until the newly requested response really arrives', async () => {
  mount(); await ready(); await accepted(await review());
  holdNext = true; refreshFile();
  await waitFor(() => expect(held).not.toBeNull());
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding();
  const pending = held;
  if (!pending) throw new Error('Missing delayed matching preview metadata');
  const value = fresh(); versions[VERSION] = value;
  await act(async () => { pending.resolve(structuredClone(value)); await pending.promise; });
  await screen.findByRole('button', { name: '查看本次预览' });
  expect(screen.queryByText('fresh_value · integer', { exact: true })).toBeNull();
  expect(writes()).toHaveLength(1);
});

it('keeps a failed accepted parse from regaining landing or resubmitting automatically', async () => {
  mount(); await ready(); await accepted(await review());
  await refreshed({ ...file(), job_id: JOB, status: 'failed', error_code: 'file_parse_failed' });
  await screen.findByText('本次重新解析未完成，旧结构不会作为本次结果展示。', { exact: true });
  expect(screen.queryByText('old_value · string', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

it.each(['synthetic-invalid-id', OLD_JOB])('warns about an invalid or previous task receipt %s without a fake link or a second submission', async jobId => {
  postReceipt = { job_id: jobId };
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/有效任务编号.*请勿重复提交/);
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  for (const button of screen.queryAllByRole('button', { name: '修改解析选项' })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  noLanding(); expect(writes()).toHaveLength(1);
});

it('distinguishes an explicit backend rejection and requires a fresh read before the user may confirm new options', async () => {
  postError = new ApiError({ status: 409, code: 'file_version_not_ready', message: '合成前序任务仍在处理' });
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未受理/);
  expect(screen.queryByText(/未能确认重新解析是否受理/)).toBeNull();
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  const before = fileReads().length;
  postError = null;
  fireEvent.click(screen.getByRole('button', { name: '刷新后重新核对选项' }));
  await waitFor(() => expect(fileReads()).toHaveLength(before + 1));
  await ready();
  expect(writes()).toHaveLength(1);
  const current = await edit();
  expect((within(current).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('auto');
  expect(writes()).toHaveLength(1);
});

it('treats an uncertain network result as unconfirmed and never invents a task link or resubmits it', async () => {
  postError = new TypeError('Synthetic request outcome is unknown');
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未能确认重新解析是否受理.*请勿重复提交/);
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(screen.queryByText(/未受理/)).toBeNull();
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.getAllByRole('link').some(link => (link.getAttribute('href') ?? '').startsWith('/tasks?job='))).toBe(false);
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  for (const button of screen.queryAllByRole('button', { name: '修改解析选项' })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  expect(writes()).toHaveLength(1);
});

it('can submit a reparse from an identified failed CSV while preserving the six stored fields', async () => {
  versions[VERSION] = { ...file(), status: 'failed', error_code: 'file_parse_failed' };
  mount(); await ready(); await accepted(await review());
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'gb18030', delimiter: ';', skip_rows: 7, header: false, format: null, sheets: [],
  } } }]]);
});

it('does not carry an edited confirmation to another version or replay it on return', async () => {
  mount(); await ready(); await review();
  await changeVersion(OTHER); await ready(OTHER);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  await changeVersion(VERSION); await ready();
  const current = await edit();
  expect((within(current).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('auto');
  expect(writes()).toHaveLength(0);
});

it('ignores a delayed previous-version acceptance and does not attach it to the current version', async () => {
  holdPost = deferred<{ job_id: unknown } | null>();
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await changeVersion(OTHER); await ready(OTHER);
  const pending = holdPost;
  if (!pending) throw new Error('Expected a delayed owned synthetic receipt');
  await act(async () => { pending.resolve({ job_id: JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByText(new RegExp(JOB))).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(writes()).toHaveLength(1);
});

it.each(['user', 'tenant'] as const)('clears the draft when the current %s changes', async identity => {
  mount(); await ready(); await review();
  me = identity === 'user'
    ? { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000714' } }
    : { ...me, tenant: { ...me.tenant, id: '00000000-0000-4000-8000-000000000715' } };
  await changeSession();
  await waitFor(() => expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/me')).toHaveLength(2));
  await ready();
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  const current = await edit();
  expect((within(current).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('auto');
  expect(writes()).toHaveLength(0);
});

it.each(['user', 'tenant'] as const)('ignores an accepted old-session receipt after the current %s changes', async identity => {
  holdPost = deferred<{ job_id: unknown } | null>();
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  me = identity === 'user'
    ? { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000716' } }
    : { ...me, tenant: { ...me.tenant, id: '00000000-0000-4000-8000-000000000717' } };
  await changeSession(); await ready();
  const pending = holdPost;
  if (!pending) throw new Error('Missing the owned previous-session receipt');
  await act(async () => { pending.resolve({ job_id: JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByText(new RegExp(JOB))).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(writes()).toHaveLength(1);
});

const badStored: [string, (options: Record<string, unknown>) => Record<string, unknown>][] = [
  ...['encoding', 'delimiter', 'skip_rows', 'header', 'format_hint', 'sheets'].map((key): [string, (options: Record<string, unknown>) => Record<string, unknown>] => [
    'missing ' + key, value => Object.fromEntries(Object.entries(value).filter(([name]) => name !== key)),
  ]),
  ['extra saved field', value => ({ ...value, extra: true })],
  ['input-only auto stored as an encoding', value => ({ ...value, encoding: 'auto' })],
  ['unsupported delimiter', value => ({ ...value, delimiter: ':' })],
  ['non-boolean saved header', value => ({ ...value, header: 'false' })],
  ['non-integral skipped rows', value => ({ ...value, skip_rows: 1.5 })],
  ['skipped rows above the saved bound', value => ({ ...value, skip_rows: 101 })],
  ['XLSX hint in CSV metadata', value => ({ ...value, format_hint: 'xlsx' })],
  ['nonempty CSV sheet selection', value => ({ ...value, sheets: ['CSV'] })],
];
it.each(badStored)('does not reconstruct or default stored options with %s', async (_name, change) => {
  versions[VERSION] = { ...file(), options: change(stored()) };
  mount(); await ready();
  expect(screen.getByText('old_value · string', { exact: true })).toBeTruthy();
  noReparseWrite();
});

const unavailable: [string, () => void][] = [
  ['unidentified .csv suffix', () => { versions[VERSION] = { ...file(), format: null }; }],
  ['XLSX file', () => { versions[VERSION] = { ...file(), format: 'xlsx' }; }],
  ['an active parse', () => { versions[VERSION] = { ...file(), status: 'parsing' }; }],
  ['previous job identity missing', () => { versions[VERSION] = { ...file(), job_id: null }; }],
  ['previous job identity malformed', () => { versions[VERSION] = { ...file(), job_id: 'not-a-job-uuid' }; }],
  ['deleted original', () => { versions[VERSION] = { ...file(), original_deleted_at: '2026-12-25T00:00:00Z' }; }],
  ['tier 2', () => { me = { ...me, deployment: { ...me.deployment, tier: 2 } }; }],
  ['worker unavailable', () => { me = { ...me, deployment: { ...me.deployment, worker: false } }; }],
  ['management feature absent', () => { me = { ...me, features: [] }; }],
  ['returned source not manageable', () => { currentSource = { ...currentSource, my_actions: ['discover'] }; }],
  ['tenant identity absent', () => { me = { ...me, tenant: { ...me.tenant, id: '' } }; }],
  ['user identity absent', () => { me = { ...me, user: { ...me.user, id: '' } }; }],
];
it.each(unavailable)('keeps the ordinary preview read-only for %s instead of inventing reparse eligibility', async (_name, change) => {
  change(); mount(); await ready();
  expect(screen.getByText('old_value · string', { exact: true })).toBeTruthy();
  noReparseWrite();
});
