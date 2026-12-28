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
type Sheet = Record<string, unknown>;
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
const VERSION = '00000000-0000-4000-8000-000000000901';
const OTHER = '00000000-0000-4000-8000-000000000902';
const SOURCE = '00000000-0000-4000-8000-000000000903';
const JOB = '00000000-0000-4000-8000-000000000904';
const OLD_JOB = '00000000-0000-4000-8000-000000000905';
const OTHER_SOURCE = '00000000-0000-4000-8000-000000000906';
const REPARSE = '/file-versions/' + VERSION + '/reparse';
const sheetName = (index: number): string => 'Sheet ' + String(index).padStart(2, '0');
const DEFAULT_NAMES = Array.from({ length: 20 }, (_, index) => sheetName(index + 1));
const CHANGED_NAMES = Array.from({ length: 20 }, (_, index) => sheetName(index + 2));
function member(): Me {
  return {
    user: { id: '00000000-0000-4000-8000-000000000910', name: '合成成员', email: 'xlsx-reparse@example.invalid', identity: 'member' },
    tenant: { id: '00000000-0000-4000-8000-000000000911', name: '合成机构' },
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
    id: SOURCE, key: 'synthetic_workbook', name: '合成工作簿源', type: 'file', description: '',
    config: {}, config_redacted: false, credentials: {}, allow_actions: false,
    max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null, config_version_tested: 1, needs_retest: false },
    discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: null, truncated: false },
    config_version: 1, owner: { id: '00000000-0000-4000-8000-000000000912', name: '合成成员' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: {}, my_actions: ['discover', 'manage'],
  };
}
function stored(): Record<string, unknown> {
  return { encoding: 'utf-16-le', delimiter: '|', skip_rows: 7, header: false, format_hint: null, sheets: [] };
}
function manifest(selectedNames = DEFAULT_NAMES, fresh = false): Sheet[] {
  const selected = new Set(selectedNames);
  const visible = Array.from({ length: 21 }, (_, index): Sheet => {
    const name = sheetName(index + 1);
    return selected.has(name)
      ? { name, hidden: false, selected: true, rows: fresh ? 3 : 2, cols: 1,
        columns: [{ name: (fresh ? 'fresh_' : 'old_') + String(index + 1).padStart(2, '0'), type: fresh ? 'integer' : 'string' }] }
      : { name, hidden: false, selected: false };
  });
  return [...visible, { name: 'Hidden notes', hidden: true, selected: false }];
}
function file(id = VERSION): FileResponse {
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'synthetic-workbook.xlsx' : 'other-workbook.xlsx',
    size_bytes: 96, sha256: '0'.repeat(64), format: 'xlsx', encoding: '',
    encoding_confidence: 0, options: stored(), status: 'ready', error_code: '', error_details: null,
    job_id: OLD_JOB, original_deleted_at: null, created_at: '2026-12-24T00:00:00Z',
    parsed_at: '2026-12-24T00:00:01Z', sheets: manifest(),
  };
}
function fresh(): FileResponse {
  return { ...file(), job_id: JOB, options: { ...stored(), sheets: [...CHANGED_NAMES] },
    parsed_at: '2026-12-24T00:01:00Z', sheets: manifest(CHANGED_NAMES, true) };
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
let failNextRead: boolean;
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
  holdNext = false; failNextRead = false; held = null; holdPost = null; postReceipt = { job_id: JOB }; postError = null;
  unexpected = []; navigateTo = null; refreshSession = null;
  fake.request.mockReset().mockImplementation(async (method, path, options) => {
    if (method === 'GET') {
      if (path === '/me') return structuredClone(me);
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/sources/' + SOURCE) return structuredClone(currentSource);
      if (path === '/sources/' + OTHER_SOURCE) return { ...structuredClone(currentSource), id: OTHER_SOURCE };
      const match = /^\/file-versions\/([0-9a-f-]+)$/.exec(path);
      const value = match?.[1] ? versions[match[1]] : undefined;
      if (value) {
        if (failNextRead) { failNextRead = false; throw new ApiError({ status: 503, code: 'service_unavailable', message: '合成元数据暂不可用' }); }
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
    throw new Error('Unexpected request outside the owned synthetic XLSX-reparse scenario');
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
  return <output>合成工作簿路由</output>;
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
async function changeVersion(id: string): Promise<void> {
  const navigate = navigateTo;
  if (!navigate) throw new Error('Missing the owned route navigation harness');
  await act(async () => { navigate('/file-versions/' + id); });
}
async function changeSession(): Promise<void> {
  const refresh = refreshSession;
  if (!refresh) throw new Error('Missing the synthetic session refresh harness');
  await act(async () => { await refresh(); });
}
async function edit(): Promise<HTMLElement> {
  const button = await screen.findByRole('button', { name: '改选解析工作表' });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(button);
  return await screen.findByRole('dialog', { name: '改选 XLSX 解析工作表' });
}
function toggle(dialog: HTMLElement, index: number): void {
  fireEvent.click(within(dialog).getByRole('checkbox', { name: '选择解析 ' + sheetName(index) }));
}
async function review(): Promise<HTMLElement> {
  const dialog = await edit();
  toggle(dialog, 1); toggle(dialog, 21);
  fireEvent.click(within(dialog).getByRole('button', { name: '核对工作表选择' }));
  return await screen.findByRole('dialog', { name: '确认重新解析' });
}
function confirm(dialog: HTMLElement): void {
  fireEvent.click(within(dialog).getByRole('button', { name: '确认重新解析' }));
}
function refreshFile(): void {
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
}
function noLanding(): void {
  for (const button of screen.queryAllByRole('button', { name: /^(预览落地|确认落地|确认提交)$/ })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  for (const box of screen.queryAllByRole('checkbox', { name: '选择落地' })) {
    expect((box as HTMLInputElement).disabled).toBe(true);
  }
}
function noEdit(): void {
  for (const button of screen.queryAllByRole('button', { name: /^(改选解析工作表|核对工作表选择|确认重新解析)$/ })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  expect(writes()).toHaveLength(0);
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
function sheet(name: string): HTMLElement {
  const row = screen.getByText(name, { exact: true }).closest('li, .ant-list-item');
  if (!(row instanceof HTMLElement)) throw new Error('Missing the returned synthetic sheet row');
  return row;
}

it('uses the production route to select visible sheet 21, preserve five options and manually view only the matching fresh workbook', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    expect(screen.getByText('Sheet 21', { exact: true })).toBeTruthy();
    expect(within(sheet('Sheet 21')).queryByRole('checkbox', { name: '选择落地' })).toBeNull();
    const dialog = await edit();
    expect(within(dialog).queryByRole('checkbox', { name: '选择解析 Hidden notes' })).toBeNull();
    expect(within(dialog).queryByRole('textbox')).toBeNull();
    toggle(dialog, 1); toggle(dialog, 21);
    fireEvent.click(within(dialog).getByRole('button', { name: '核对工作表选择' }));
    const confirmation = await screen.findByRole('dialog', { name: '确认重新解析' });
    expect(within(within(confirmation).getByRole('list', { name: '原解析工作表' })).getAllByRole('listitem').map(row => row.textContent)).toEqual(DEFAULT_NAMES);
    expect(within(within(confirmation).getByRole('list', { name: '本次解析工作表' })).getAllByRole('listitem').map(row => row.textContent)).toEqual(CHANGED_NAMES);
    expect(writes()).toHaveLength(0);
    await accepted(confirmation);
    expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
      encoding: 'utf-16-le', delimiter: '|', skip_rows: 7, header: false, format: null, sheets: CHANGED_NAMES,
    } } }]]);
    expect(screen.getByRole('link', { name: '在任务中心查看重新解析进度' }).getAttribute('href')).toBe('/app/tasks?job=' + JOB);
    expect(screen.queryByText('old_01 · string', { exact: true })).toBeNull();
    expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
    noLanding();
    await refreshed(fresh());
    expect(screen.queryByText('fresh_21 · integer', { exact: true })).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: '查看本次预览' }));
    await screen.findByText('fresh_21 · integer', { exact: true });
    expect(within(sheet('Sheet 01')).queryByRole('checkbox', { name: '选择落地' })).toBeNull();
    expect((within(sheet('Sheet 21')).getByRole('checkbox', { name: '选择落地' }) as HTMLInputElement).checked).toBe(false);
    expect(screen.queryByText('old_01 · string', { exact: true })).toBeNull();
    expect(writes()).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('treats default empty sheets and the first twenty checked visible sheets as the same effective selection', async () => {
  mount(); await ready(); const dialog = await edit();
  expect(within(dialog).getAllByRole('checkbox').filter(box => (box as HTMLInputElement).checked)).toHaveLength(20);
  expect((within(dialog).getByRole('button', { name: '核对工作表选择' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(within(dialog).getByRole('button', { name: '核对工作表选择' }));
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it('does not call a different historical explicit sheet order a selection change', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), sheets: [...DEFAULT_NAMES].reverse() } };
  mount(); await ready(); const dialog = await edit();
  expect(within(dialog).getAllByRole('checkbox').filter(box => (box as HTMLInputElement).checked)).toHaveLength(20);
  expect((within(dialog).getByRole('button', { name: '核对工作表选择' }) as HTMLButtonElement).disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('emits changed selections in workbook order even when the user checks the later sheet first', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), sheets: [sheetName(1)], format_hint: 'xlsx', encoding: null },
    sheets: manifest([sheetName(1)]) };
  mount(); await ready(); const dialog = await edit();
  toggle(dialog, 1); toggle(dialog, 21); toggle(dialog, 2);
  fireEvent.click(within(dialog).getByRole('button', { name: '核对工作表选择' }));
  const confirmation = await screen.findByRole('dialog', { name: '确认重新解析' });
  expect(within(within(confirmation).getByRole('list', { name: '本次解析工作表' })).getAllByRole('listitem').map(row => row.textContent)).toEqual([sheetName(2), sheetName(21)]);
  await accepted(confirmation);
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'auto', delimiter: '|', skip_rows: 7, header: false, format: 'xlsx', sheets: [sheetName(2), sheetName(21)],
  } } }]]);
});

it('does not silently remove one of twenty selected sheets when the user temporarily checks a twenty-first', async () => {
  mount(); await ready(); const dialog = await edit();
  toggle(dialog, 21);
  expect(within(dialog).getAllByRole('checkbox').filter(box => (box as HTMLInputElement).checked)).toHaveLength(21);
  expect((within(dialog).getByRole('button', { name: '核对工作表选择' }) as HTMLButtonElement).disabled).toBe(true);
  expect(writes()).toHaveLength(0);
  toggle(dialog, 1);
  expect(within(dialog).getAllByRole('checkbox').filter(box => (box as HTMLInputElement).checked)).toHaveLength(20);
  expect((within(dialog).getByRole('button', { name: '核对工作表选择' }) as HTMLButtonElement).disabled).toBe(false);
});

it('does not submit an empty selection or reinterpret it as the default first twenty sheets', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), sheets: [sheetName(1)] }, sheets: manifest([sheetName(1)]) };
  mount(); await ready(); const dialog = await edit(); toggle(dialog, 1);
  expect(within(dialog).getAllByRole('checkbox').filter(box => (box as HTMLInputElement).checked)).toHaveLength(0);
  expect((within(dialog).getByRole('button', { name: '核对工作表选择' }) as HTMLButtonElement).disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('cancels an edit without altering the stored workbook or starting a task', async () => {
  const before = structuredClone(versions[VERSION]);
  mount(); await ready(); const dialog = await edit(); toggle(dialog, 1); toggle(dialog, 21);
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '改选 XLSX 解析工作表' })).toBeNull());
  expect(screen.getByText('old_01 · string', { exact: true })).toBeTruthy();
  expect(versions[VERSION]).toEqual(before);
  expect(writes()).toHaveLength(0);
});

it('cancels the confirmation and restores the actual old selection on the next edit', async () => {
  mount(); await ready(); const dialog = await review();
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull());
  const next = await edit();
  expect((within(next).getByRole('checkbox', { name: '选择解析 Sheet 01' }) as HTMLInputElement).checked).toBe(true);
  expect((within(next).getByRole('checkbox', { name: '选择解析 Sheet 21' }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it('requires manual clearance of an existing landing draft before opening workbook selection', async () => {
  mount(); await ready();
  const box = within(sheet('Sheet 01')).getByRole('checkbox', { name: '选择落地' });
  await waitFor(() => expect((box as HTMLInputElement).disabled).toBe(false));
  fireEvent.click(box);
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 Sheet 01' }), { target: { value: 'orders' } });
  const entry = screen.getByRole('button', { name: '改选解析工作表' }) as HTMLButtonElement;
  expect(entry.disabled).toBe(true);
  fireEvent.click(entry);
  expect((screen.getByRole('textbox', { name: '逻辑表名 Sheet 01' }) as HTMLInputElement).value).toBe('orders');
  expect(screen.queryByRole('dialog', { name: '改选 XLSX 解析工作表' })).toBeNull();
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: '清除落地草稿' }));
  expect(screen.queryByRole('textbox', { name: '逻辑表名 Sheet 01' })).toBeNull();
  await edit(); noLanding(); expect(writes()).toHaveLength(0);
});

it('closes a confirmation and freezes the old selection during a delayed same-path metadata refresh', async () => {
  mount(); await ready(); const dialog = await review();
  const before = fileReads().length; holdNext = true;
  fireEvent.click(within(dialog).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(held).not.toBeNull());
  expect(fileReads()).toHaveLength(before + 1);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  noEdit(); noLanding();
  const pending = held;
  if (!pending) throw new Error('Expected the owned delayed metadata refresh');
  await act(async () => { pending.resolve(file()); await pending.promise; });
  await ready();
  const current = await edit();
  expect((within(current).getByRole('checkbox', { name: '选择解析 Sheet 01' }) as HTMLInputElement).checked).toBe(true);
  expect((within(current).getByRole('checkbox', { name: '选择解析 Sheet 21' }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it('does not reuse a vanished sheet from the previous confirmation after refresh', async () => {
  mount(); await ready(); const dialog = await review(); holdNext = true;
  fireEvent.click(within(dialog).getByRole('button', { name: '刷新并重新核对' }));
  await waitFor(() => expect(held).not.toBeNull());
  const pending = held;
  if (!pending) throw new Error('Missing the owned changed-workbook refresh');
  const value = { ...file(), sheets: file().sheets.filter(row => row.name !== sheetName(21)) };
  versions[VERSION] = value;
  await act(async () => { pending.resolve(structuredClone(value)); await pending.promise; });
  await ready(); const current = await edit();
  expect(within(current).queryByRole('checkbox', { name: '选择解析 Sheet 21' })).toBeNull();
  expect((within(current).getByRole('button', { name: '核对工作表选择' }) as HTMLButtonElement).disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('does not promote retained workbook structures while the accepted parse is only uploaded', async () => {
  mount(); await ready(); await accepted(await review());
  expect(versions[VERSION]?.status).toBe('uploaded');
  expect(screen.queryByText('old_01 · string', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

it('waits for the actual matching new metadata response before offering this preview', async () => {
  mount(); await ready(); await accepted(await review());
  // The same version/job/selection cannot prove this preview when recorded upload identity differs.
  for (const changed of [ { ...fresh(), size_bytes: file().size_bytes + 1 }, { ...fresh(), sha256: '1'.repeat(64) } ]) {
    await refreshed(changed);
    expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
    expect(screen.queryByText('fresh_21 · integer', { exact: true })).toBeNull();
    noLanding(); expect(writes()).toHaveLength(1);
  }
  holdNext = true; refreshFile();
  await waitFor(() => expect(held).not.toBeNull());
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull(); noLanding();
  const pending = held;
  if (!pending) throw new Error('Missing the owned matching fresh response');
  const value = fresh(); versions[VERSION] = value;
  await act(async () => { pending.resolve(structuredClone(value)); await pending.promise; });
  await screen.findByRole('button', { name: '查看本次预览' });
  expect(screen.queryByText('fresh_21 · integer', { exact: true })).toBeNull();
  expect(writes()).toHaveLength(1);
});

const mismatches: [string, (value: FileResponse) => FileResponse][] = [
  ['another job', value => ({ ...value, job_id: OLD_JOB })],
  ['another format', value => ({ ...value, format: 'csv' })],
  ['a changed retained header', value => ({ ...value, options: { ...value.options, header: true } })],
  ['a changed submitted sheet order', value => ({ ...value, options: { ...value.options, sheets: [...CHANGED_NAMES].reverse() } })],
  ['a missing workbook entry', value => ({ ...value, sheets: value.sheets.filter(row => row.name !== sheetName(1)) })],
  ['a changed hidden flag', value => ({ ...value, sheets: value.sheets.map(row => row.name === sheetName(1) ? { ...row, hidden: true } : row) })],
  ['a reordered workbook catalogue', value => ({ ...value, sheets: [...value.sheets].reverse() })],
  ['the old actual selected set', value => ({ ...value, sheets: manifest(DEFAULT_NAMES, true) })],
  ['a newly selected sheet without parsed columns', value => ({ ...value, sheets: value.sheets.map(row => row.name === sheetName(21)
    ? { name: sheetName(21), hidden: false, selected: true } : row) })],
];
it.each(mismatches)('does not call old or mismatched structures this task preview for %s', async (_name, change) => {
  mount(); await ready(); await accepted(await review());
  await refreshed(change(fresh()));
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(screen.queryByText('fresh_21 · integer', { exact: true })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

it('does not expose the retained old workbook after the accepted reparse fails', async () => {
  mount(); await ready(); await accepted(await review());
  await refreshed({ ...file(), job_id: JOB, status: 'failed', error_code: 'file_parse_failed' });
  await screen.findByText('本次重新解析未完成，旧结构不会作为本次结果展示。', { exact: true });
  expect(screen.queryByText('old_01 · string', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

it.each(['untrackable-receipt', OLD_JOB, null])('keeps the invalid or previous task receipt %s from permitting another submission', async id => {
  postReceipt = { job_id: id };
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/有效任务编号.*请勿重复提交/);
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding();
  for (const button of screen.queryAllByRole('button', { name: '改选解析工作表' })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  expect(writes()).toHaveLength(1);
});

it('reports an explicit not-ready rejection as unaccepted and requires manual refresh before editing again', async () => {
  postError = new ApiError({ status: 409, code: 'file_version_not_ready', message: '合成前序任务仍在处理' });
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未受理/);
  expect(screen.queryByText(/未能确认重新解析是否受理/)).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  const before = fileReads().length; postError = null;
  fireEvent.click(screen.getByRole('button', { name: '刷新后重新核对选项' }));
  await waitFor(() => expect(fileReads()).toHaveLength(before + 1));
  await ready(); const dialog = await edit();
  expect((within(dialog).getByRole('checkbox', { name: '选择解析 Sheet 01' }) as HTMLInputElement).checked).toBe(true);
  expect(writes()).toHaveLength(1);
});

it('keeps an uncertain outcome unconfirmed without inventing a task link or automatically resubmitting', async () => {
  postError = new TypeError('Synthetic request outcome is unknown');
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未能确认重新解析是否受理.*请勿重复提交/);
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(screen.queryByText(/未受理/)).toBeNull();
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

it('does not reopen uncertain submission after a failed refresh and a later return of the same old ready workbook', async () => {
  postError = new TypeError('Synthetic request outcome is unknown');
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未能确认重新解析是否受理.*请勿重复提交/);
  failNextRead = true; refreshFile();
  await screen.findByText('service_unavailable', { exact: true });
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(writes()).toHaveLength(1);
  fireEvent.click(screen.getByRole('button', { name: /^重\s*试$/ }));
  await ready();
  await screen.findByText(/未能确认重新解析是否受理.*请勿重复提交/);
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  for (const button of screen.queryAllByRole('button', { name: '改选解析工作表' })) {
    expect((button as HTMLButtonElement).disabled).toBe(true);
  }
  noLanding(); expect(writes()).toHaveLength(1);
});

it('does not carry an edited confirmation to another workbook or replay it on return', async () => {
  mount(); await ready(); await review();
  await changeVersion(OTHER); await ready(OTHER);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  await changeVersion(VERSION); await ready();
  const current = await edit();
  expect((within(current).getByRole('checkbox', { name: '选择解析 Sheet 01' }) as HTMLInputElement).checked).toBe(true);
  expect((within(current).getByRole('checkbox', { name: '选择解析 Sheet 21' }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it('ignores a delayed previous-workbook receipt after navigation', async () => {
  holdPost = deferred<{ job_id: unknown } | null>();
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  await changeVersion(OTHER); await ready(OTHER);
  const pending = holdPost;
  if (!pending) throw new Error('Missing the owned previous-workbook receipt');
  await act(async () => { pending.resolve({ job_id: JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByText(new RegExp(JOB))).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(writes()).toHaveLength(1);
});

it.each(['user', 'tenant'] as const)('clears the workbook draft when the current %s changes', async identity => {
  mount(); await ready(); await review();
  me = identity === 'user'
    ? { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000914' } }
    : { ...me, tenant: { ...me.tenant, id: '00000000-0000-4000-8000-000000000915' } };
  await changeSession();
  await waitFor(() => expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/me')).toHaveLength(2));
  await ready();
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  const current = await edit();
  expect((within(current).getByRole('checkbox', { name: '选择解析 Sheet 21' }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it.each(['user', 'tenant'] as const)('does not show a previous %s receipt to the new session', async identity => {
  holdPost = deferred<{ job_id: unknown } | null>();
  mount(); await ready(); confirm(await review());
  await waitFor(() => expect(writes()).toHaveLength(1));
  me = identity === 'user'
    ? { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000916' } }
    : { ...me, tenant: { ...me.tenant, id: '00000000-0000-4000-8000-000000000917' } };
  await changeSession(); await ready();
  const pending = holdPost;
  if (!pending) throw new Error('Missing the owned previous-session receipt');
  await act(async () => { pending.resolve({ job_id: JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByText(new RegExp(JOB))).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(writes()).toHaveLength(1);
});

it('does not attribute a receipt to a newly returned different source on the same route', async () => {
  mount(); await ready(); await accepted(await review());
  await refreshed({ ...file(), source_id: OTHER_SOURCE });
  await waitFor(() => expect(screen.getByRole('link', { name: '返回数据源' }).getAttribute('href')).toBe('/sources/' + OTHER_SOURCE));
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(writes()).toHaveLength(1);
  // Even plausible ready rows from the other source must not restore old actions or appear as this result.
  await refreshed({ ...fresh(), source_id: OTHER_SOURCE });
  expect(screen.queryByText('fresh_21 · integer', { exact: true })).toBeNull();
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding(); expect(writes()).toHaveLength(1);
});

const badStored: [string, (options: Record<string, unknown>) => Record<string, unknown>][] = [
  ...['encoding', 'delimiter', 'skip_rows', 'header', 'format_hint', 'sheets'].map((key): [string, (options: Record<string, unknown>) => Record<string, unknown>] => [
    'missing ' + key, value => Object.fromEntries(Object.entries(value).filter(([name]) => name !== key)),
  ]),
  ['an extra saved field', value => ({ ...value, extra: true })],
  ['request-only auto stored as encoding', value => ({ ...value, encoding: 'auto' })],
  ['a CSV format hint', value => ({ ...value, format_hint: 'csv' })],
  ['an unknown saved sheet', value => ({ ...value, sheets: ['Not returned'] })],
  ['a hidden saved sheet', value => ({ ...value, sheets: ['Hidden notes'] })],
  ['a duplicate saved sheet', value => ({ ...value, sheets: [sheetName(1), sheetName(1)] })],
];
it.each(badStored)('keeps the workbook read-only rather than reconstructing options with %s', async (_name, change) => {
  versions[VERSION] = { ...file(), options: change(stored()) };
  mount(); await ready();
  expect(screen.getByText('old_01 · string', { exact: true })).toBeTruthy();
  noEdit();
});

const inconsistent: [string, (sheets: FileResponse['sheets']) => FileResponse['sheets']][] = [
  ['a duplicate workbook name', value => [...value, { name: sheetName(1), hidden: false, selected: false }]],
  ['a hidden selected item', value => value.map(row => row.name === sheetName(1) ? { ...row, hidden: true } : row)],
  ['a selected item with no parsed columns', value => value.map(row => row.name === sheetName(1)
    ? { name: sheetName(1), hidden: false, selected: true } : row)],
  ['a contradictory unselected parsed item', value => value.map(row => row.name === sheetName(21)
    ? { ...row, columns: [{ name: 'unselected_value' }], rows: 1, cols: 1 } : row)],
];
it.each(inconsistent)('does not infer a safe worksheet inventory from %s', async (_name, change) => {
  versions[VERSION] = { ...file(), sheets: change(file().sheets) };
  mount(); await ready(); noEdit();
});

const unavailable: [string, () => void][] = [
  ['an unidentified xlsx suffix', () => { versions[VERSION] = { ...file(), format: null }; }],
  ['a failed parse retaining an old workbook', () => { versions[VERSION] = { ...file(), status: 'failed', error_code: 'file_parse_failed' }; }],
  ['an uploaded parse retaining an old workbook', () => { versions[VERSION] = { ...file(), status: 'uploaded' }; }],
  ['a missing previous job', () => { versions[VERSION] = { ...file(), job_id: null }; }],
  ['a malformed previous job', () => { versions[VERSION] = { ...file(), job_id: 'not-a-job-uuid' }; }],
  ['a deleted original', () => { versions[VERSION] = { ...file(), original_deleted_at: '2026-12-25T00:00:00Z' }; }],
  ['tier 2', () => { me = { ...me, deployment: { ...me.deployment, tier: 2 } }; }],
  ['an unavailable worker', () => { me = { ...me, deployment: { ...me.deployment, worker: false } }; }],
  ['no source-management feature', () => { me = { ...me, features: [] }; }],
  ['a read-only returned source', () => { currentSource = { ...currentSource, my_actions: ['discover'] }; }],
  ['a missing tenant identity', () => { me = { ...me, tenant: { ...me.tenant, id: '' } }; }],
  ['a missing user identity', () => { me = { ...me, user: { ...me.user, id: '' } }; }],
];
it.each(unavailable)('does not invent workbook-editing eligibility for %s', async (_name, change) => {
  change(); mount(); await ready();
  expect(screen.getByText('old_01 · string', { exact: true })).toBeTruthy();
  noEdit();
});

it('does not display or edit another returned file identity under the current route', async () => {
  versions[VERSION] = { ...file(), id: OTHER };
  mount();
  await screen.findByText('文件版本与当前地址不一致，请刷新核对。', { exact: true });
  expect(screen.queryByText('synthetic-workbook.xlsx', { exact: true })).toBeNull();
  expect(fake.request.mock.calls.some(([method, path]) => method === 'GET' && path === '/sources/' + SOURCE)).toBe(false);
  noEdit();
});
