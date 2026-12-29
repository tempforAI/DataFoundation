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
// Owned synthetic request responses exercise the normal UI route only.
// Returned rows, columns and task status are fixtures, not proof of CSV worker or database execution.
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
      columns: [{ name: 'col_1', type: 'string' }] }],
  };
}
function fresh(id = VERSION, jobId = JOB): FileResponse {
  return { ...file(id), ...versions[id], status: 'ready', job_id: jobId,
    encoding: 'utf-8', parsed_at: '2026-12-24T00:01:00Z',
    sheets: [{ name: 'CSV', hidden: false, selected: true, rows: 2, cols: 2,
      columns: [{ name: 'row_code', type: 'string' }, { name: 'row_total', type: 'integer' }] }],
  };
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
const SKIP_LABEL = '跳过开头的记录数';
const HEADER_LABEL = '将跳过后的首条非空记录作为表头';
function setRows(dialog: HTMLElement, skip: string, header: boolean): void {
  fireEvent.change(within(dialog).getByRole('textbox', { name: SKIP_LABEL }), { target: { value: skip } });
  const checkbox = within(dialog).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement;
  if (checkbox.checked !== header) fireEvent.click(checkbox);
}
async function review(skip = '1', header = true): Promise<HTMLElement> {
  const dialog = await edit();
  setRows(dialog, skip, header);
  const next = within(dialog).getByRole('button', { name: '核对修改' }) as HTMLButtonElement;
  expect(next.disabled).toBe(false);
  fireEvent.click(next);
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

it('uses the production route for a confirmed skip edit and shows the synthetic two-row two-column result only after a matching fresh read and manual view', async () => {
  const saved = { encoding: 'gb18030', delimiter: ';', skip_rows: 0, header: true, format_hint: 'csv', sheets: [] };
  // Failed attempts can retain the old recognized CSV structure; the new attempt must not reuse it.
  versions[VERSION] = { ...file(), options: saved, status: 'failed', error_code: 'file_parse_failed' };
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/file-versions/' + VERSION);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    await ready();
    const dialog = await review('1', true);
    const list = within(dialog).getByRole('list', { name: '解析选项修改清单' });
    expect(within(list).getByText('跳过开头的记录数：0 → 1', { exact: true })).toBeTruthy();
    expect(within(list).getByText('表头：是 → 是', { exact: true })).toBeTruthy();
    expect(window.location.pathname).toBe('/app/file-versions/' + VERSION);
    expect(versions[VERSION]?.options).toEqual(saved);
    expect(writes()).toHaveLength(0);
    const submit = within(dialog).getByRole('button', { name: '确认重新解析' });
    act(() => { fireEvent.click(submit); fireEvent.click(submit); });
    await waitFor(() => expect(writes()).toHaveLength(1));
    await screen.findByRole('link', { name: '在任务中心查看重新解析进度' });
    await ready();
    expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
      encoding: 'gb18030', delimiter: ';', skip_rows: 1, header: true, format: 'csv', sheets: [],
    } } }]]);
    expect(screen.getByRole('link', { name: '在任务中心查看重新解析进度' }).getAttribute('href')).toBe('/app/tasks?job=' + JOB);
    expect(versions[VERSION]?.status).toBe('uploaded');
    expect(screen.queryByText('col_1 · string', { exact: true })).toBeNull();
    expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
    noLanding();
    await refreshed({ ...fresh(), encoding: 'gb18030', encoding_confidence: null });
    const view = await screen.findByRole('button', { name: '查看本次预览' });
    expect(screen.queryByText('row_code · string', { exact: true })).toBeNull();
    fireEvent.click(view);
    await screen.findByText('row_code · string', { exact: true });
    expect(screen.getByText('row_total · integer', { exact: true })).toBeTruthy();
    expect(screen.getByText('2 行', { exact: true })).toBeTruthy();
    expect(screen.getByText('2 列', { exact: true })).toBeTruthy();
    expect(screen.getAllByRole('checkbox', { name: '选择落地' }).every(box => !(box as HTMLInputElement).checked)).toBe(true);
    expect(writes()).toHaveLength(1);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('confirms header false without changing the other five wire fields and displays only the returned synthetic three-record metadata', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), header: true }, sheets: [{
    name: 'CSV', hidden: false, selected: true, rows: 2, cols: 2,
    columns: [{ name: 'row_code', type: 'string' }, { name: 'row_total', type: 'integer' }],
  }] };
  mount(); await ready();
  const dialog = await review('7', false);
  expect(within(dialog).getByText('表头：是 → 否', { exact: true })).toBeTruthy();
  expect(within(dialog).getByText('跳过开头的记录数：7 → 7', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0);
  await accepted(dialog);
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'auto', delimiter: 'auto', skip_rows: 7, header: false, format: null, sheets: [],
  } } }]]);
  const value = { ...fresh(), sheets: [{
    name: 'CSV', hidden: false, selected: true, rows: 3, cols: 2,
    columns: [{ name: 'col_1', type: 'string' }, { name: 'col_2', type: 'string' }],
  }] };
  await refreshed(value);
  expect(screen.queryByText('col_1 · string', { exact: true })).toBeNull();
  fireEvent.click(await screen.findByRole('button', { name: '查看本次预览' }));
  await screen.findByText('col_1 · string', { exact: true });
  expect(screen.getByText('col_2 · string', { exact: true })).toBeTruthy();
  expect(screen.getByText('3 行', { exact: true })).toBeTruthy();
  expect(screen.getByText('2 列', { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(1);
});

it('initializes saved false and zero exactly and explains logical records without enabling an unchanged submission', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), skip_rows: 0, header: false } };
  mount(); await ready(); const dialog = await edit();
  const skip = within(dialog).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement;
  const header = within(dialog).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement;
  expect(skip.value).toBe('0');
  expect(header.checked).toBe(false);
  expect(header.indeterminate).toBe(false);
  expect(within(dialog).getAllByRole('checkbox')).toHaveLength(1);
  expect(within(dialog).getByText('CSV 按逻辑记录跳过；引号内换行仍属于同一条记录，不另计数。启用表头时，使用跳过后的首条非空记录。可跳过 0 到 100 条记录。不启用表头时，首条非空记录保留为数据，列名按 col_1、col_2 等生成。', { exact: true })).toBeTruthy();
  const next = within(dialog).getByRole('button', { name: '核对修改' }) as HTMLButtonElement;
  expect(next.disabled).toBe(true);
  fireEvent.click(next);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it.each([0, 100])('submits the inclusive skipped-record boundary %i only after the second confirmation', async skip => {
  mount(); await ready(); const dialog = await review(String(skip), false);
  expect(within(dialog).getByText('跳过开头的记录数：7 → ' + skip, { exact: true })).toBeTruthy();
  expect(writes()).toHaveLength(0);
  await accepted(dialog);
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'auto', delimiter: 'auto', skip_rows: skip, header: false, format: null, sheets: [],
  } } }]]);
});

it.each([['001', 1], ['000', 0]] as const)(
  'keeps the legal input %s until review and sends the numeric value %i rather than a string',
  async (input, value) => {
    mount(); await ready(); const dialog = await edit();
    setRows(dialog, input, false);
    expect((within(dialog).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe(input);
    fireEvent.click(within(dialog).getByRole('button', { name: '核对修改' }));
    const confirmation = await screen.findByRole('dialog', { name: '确认重新解析' });
    expect(within(confirmation).getByText('跳过开头的记录数：7 → ' + value, { exact: true })).toBeTruthy();
    await accepted(confirmation);
    expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
      encoding: 'auto', delimiter: 'auto', skip_rows: value, header: false, format: null, sheets: [],
    } } }]]);
  },
);

const invalidSkippedRecords = [
  ['empty', ''], ['space only', ' '], ['leading space', ' 1'], ['trailing space', '1 '],
  ['negative', '-1'], ['explicit plus', '+1'], ['fraction', '1.5'], ['exponent', '1e2'],
  ['above 100', '101'], ['four digits', '1000'], ['non-ASCII digits', '０１'], ['not a number', 'NaN'],
] as const;
it.each(invalidSkippedRecords)('keeps %s input visible and blocks review without clamping, defaulting or writing', async (_name, input) => {
  const before = structuredClone(versions[VERSION]);
  mount(); await ready(); const dialog = await edit();
  setRows(dialog, input, true);
  const skip = within(dialog).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement;
  expect(skip.value).toBe(input);
  expect(skip.getAttribute('aria-invalid')).toBe('true');
  expect(within(dialog).getByText('跳过记录数须为 0 到 100 的整数。', { exact: true })).toBeTruthy();
  const next = within(dialog).getByRole('button', { name: '核对修改' }) as HTMLButtonElement;
  expect(next.disabled).toBe(true);
  fireEvent.click(next);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  expect(versions[VERSION]).toEqual(before);
  expect(writes()).toHaveLength(0);
});

it('disables review again after both editable row settings are returned to their exact saved values', async () => {
  mount(); await ready(); const dialog = await edit();
  setRows(dialog, '1', true);
  expect((within(dialog).getByRole('button', { name: '核对修改' }) as HTMLButtonElement).disabled).toBe(false);
  setRows(dialog, '7', false);
  expect((within(dialog).getByRole('button', { name: '核对修改' }) as HTMLButtonElement).disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('cancels row edits without changing metadata and reopens the saved values instead of the abandoned draft', async () => {
  const before = structuredClone(versions[VERSION]);
  mount(); await ready(); const dialog = await edit();
  setRows(dialog, '100', true);
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '修改 CSV 解析选项' })).toBeNull());
  const reopened = await edit();
  expect((within(reopened).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe('7');
  expect((within(reopened).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement).checked).toBe(false);
  expect(versions[VERSION]).toEqual(before);
  expect(writes()).toHaveLength(0);
});

it('cancels the second confirmation without submitting and does not replay its row options on reopen', async () => {
  mount(); await ready(); const dialog = await review('100', true);
  fireEvent.click(within(dialog).getByRole('button', { name: /^取\s*消$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull());
  const reopened = await edit();
  expect((within(reopened).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe('7');
  expect((within(reopened).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it('returns from confirmation for deliberate row editing without losing the other four saved fields', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), encoding: 'utf-16-le', delimiter: '\t', format_hint: 'csv' } };
  mount(); await ready(); const dialog = await review('2', true);
  fireEvent.click(within(dialog).getByRole('button', { name: '返回修改' }));
  const editing = await screen.findByRole('dialog', { name: '修改 CSV 解析选项' });
  expect((within(editing).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe('2');
  expect((within(editing).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement).checked).toBe(true);
  expect((within(editing).getByRole('combobox', { name: 'CSV 编码' }) as HTMLSelectElement).value).toBe('utf-16-le');
  expect((within(editing).getByRole('combobox', { name: 'CSV 分隔符' }) as HTMLSelectElement).value).toBe('\t');
  setRows(editing, '3', false);
  fireEvent.click(within(editing).getByRole('button', { name: '核对修改' }));
  await accepted(await screen.findByRole('dialog', { name: '确认重新解析' }));
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'utf-16-le', delimiter: '\t', skip_rows: 3, header: false, format: 'csv', sheets: [],
  } } }]]);
});

it('allows a deliberate row edit on an already identified failed CSV without guessing a format or changing retained options', async () => {
  versions[VERSION] = { ...file(), status: 'failed', error_code: 'file_parse_failed' };
  mount(); await ready(); await accepted(await review('1', true));
  expect(writes()).toEqual([['POST', REPARSE, { body: { options: {
    encoding: 'auto', delimiter: 'auto', skip_rows: 1, header: true, format: null, sheets: [],
  } } }]]);
});

it.each(['ready', 'failed'] as const)('never opens CSV row editing for an unidentified %s file based on its CSV suffix', async status => {
  versions[VERSION] = { ...file(), status, format: null, error_code: status === 'failed' ? 'file_parse_failed' : '' };
  mount(); await ready();
  expect(screen.getByText('synthetic.csv', { exact: true })).toBeTruthy();
  expect(screen.queryByRole('textbox', { name: SKIP_LABEL })).toBeNull();
  expect(screen.queryByRole('checkbox', { name: HEADER_LABEL })).toBeNull();
  expect(screen.queryByRole('button', { name: '修改解析选项' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it.each(['header', 'skip_rows'] as const)('does not invent missing saved %s before offering row edits', async key => {
  versions[VERSION] = { ...file(), options: Object.fromEntries(Object.entries(stored()).filter(([name]) => name !== key)) };
  mount(); await ready();
  expect(screen.getByText('col_1 · string', { exact: true })).toBeTruthy();
  expect(screen.queryByRole('textbox', { name: SKIP_LABEL })).toBeNull();
  expect(screen.queryByRole('checkbox', { name: HEADER_LABEL })).toBeNull();
  noReparseWrite();
});

it('does not convert an unknown saved header state into either boolean control value', async () => {
  versions[VERSION] = { ...file(), options: { ...stored(), header: 'auto' } };
  mount(); await ready();
  expect(screen.queryByRole('checkbox', { name: HEADER_LABEL })).toBeNull();
  noReparseWrite();
});

const unavailableRows: [string, () => void][] = [
  ['missing management feature', () => { me = { ...me, features: [] }; }],
  ['source management not returned', () => { currentSource = { ...currentSource, my_actions: ['discover'] }; }],
  ['worker unavailable', () => { me = { ...me, deployment: { ...me.deployment, worker: false } }; }],
];
it.each(unavailableRows)('keeps the new row controls unavailable with %s', async (_name, change) => {
  change(); mount(); await ready();
  expect(screen.getByText('col_1 · string', { exact: true })).toBeTruthy();
  expect(screen.queryByRole('textbox', { name: SKIP_LABEL })).toBeNull();
  expect(screen.queryByRole('checkbox', { name: HEADER_LABEL })).toBeNull();
  noReparseWrite();
});

it('requires manual clearing of a landing draft before row editing and never discards the mapping automatically', async () => {
  mount(); await ready();
  const row = screen.getByText('CSV', { exact: true }).closest('li, .ant-list-item');
  if (!(row instanceof HTMLElement)) throw new Error('Missing returned synthetic CSV sheet');
  const box = within(row).getByRole('checkbox', { name: '选择落地' });
  await waitFor(() => expect((box as HTMLInputElement).disabled).toBe(false));
  fireEvent.click(box);
  fireEvent.change(screen.getByRole('textbox', { name: '逻辑表名 CSV' }), { target: { value: 'owned_rows' } });
  const button = screen.getByRole('button', { name: '修改解析选项' }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  fireEvent.click(button);
  expect((screen.getByRole('textbox', { name: '逻辑表名 CSV' }) as HTMLInputElement).value).toBe('owned_rows');
  expect(screen.queryByRole('textbox', { name: SKIP_LABEL })).toBeNull();
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: '清除落地草稿' }));
  const dialog = await edit();
  expect(within(dialog).getByRole('textbox', { name: SKIP_LABEL })).toBeTruthy();
  noLanding();
  expect(writes()).toHaveLength(0);
});

it.each(['skip_rows', 'header'] as const)('does not show this task preview when a fresh ready response returns a different %s', async field => {
  mount(); await ready(); await accepted(await review('1', true));
  const current = fresh();
  const value = { ...current, options: { ...current.options, [field]: field === 'skip_rows' ? 2 : false } };
  await refreshed(value);
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(screen.queryByText('row_code · string', { exact: true })).toBeNull();
  expect(screen.queryByText('col_1 · string', { exact: true })).toBeNull();
  noLanding();
  expect(writes()).toHaveLength(1);
});

it('waits for the actually returned matching row options before offering manual preview and does not render it automatically', async () => {
  mount(); await ready(); await accepted(await review('1', true));
  holdNext = true; refreshFile();
  await waitFor(() => expect(held).not.toBeNull());
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  noLanding();
  const pending = held;
  if (!pending) throw new Error('Missing delayed synthetic CSV metadata');
  const value = fresh(); versions[VERSION] = value;
  await act(async () => { pending.resolve(structuredClone(value)); await pending.promise; });
  await screen.findByRole('button', { name: '查看本次预览' });
  expect(screen.queryByText('row_code · string', { exact: true })).toBeNull();
  expect(writes()).toHaveLength(1);
});

it('abandons an unsubmitted row confirmation on a version change and initializes the original saved values on return', async () => {
  mount(); await ready(); await review('1', true);
  await changeVersion(OTHER); await ready(OTHER);
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  await changeVersion(VERSION); await ready();
  const dialog = await edit();
  expect((within(dialog).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe('7');
  expect((within(dialog).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it('abandons row confirmation when the normal session identity changes rather than replaying the old draft', async () => {
  mount(); await ready(); await review('1', true);
  me = { ...me, user: { ...me.user, id: '00000000-0000-4000-8000-000000000714' } };
  await changeSession(); await ready();
  expect(screen.queryByRole('dialog', { name: '确认重新解析' })).toBeNull();
  const dialog = await edit();
  expect((within(dialog).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe('7');
  expect((within(dialog).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(0);
});

it('never resubmits confirmed row options after an unknown request outcome', async () => {
  postError = new TypeError('Owned synthetic outcome is unknown');
  mount(); await ready(); confirm(await review('1', true));
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未能确认重新解析是否受理.*请勿重复提交/);
  expect(screen.getByRole('link', { name: '在任务中心核对' }).getAttribute('href')).toBe('/tasks');
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect((screen.getByRole('button', { name: '修改解析选项' }) as HTMLButtonElement).disabled).toBe(true);
  noLanding();
  expect(writes()).toHaveLength(1);
});

it('locks confirmed row options on an invalid task receipt instead of manufacturing a link or replaying the POST', async () => {
  postReceipt = { job_id: 'owned-not-a-job-uuid' };
  mount(); await ready(); confirm(await review('1', true));
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/有效任务编号.*请勿重复提交/);
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect((screen.getByRole('button', { name: '修改解析选项' }) as HTMLButtonElement).disabled).toBe(true);
  noLanding();
  expect(writes()).toHaveLength(1);
});

it('requires a user-requested fresh read after an explicit not-ready rejection before new row edits can begin', async () => {
  postError = new ApiError({ status: 409, code: 'file_version_not_ready', message: 'Owned synthetic previous task is active' });
  mount(); await ready(); confirm(await review('1', true));
  await waitFor(() => expect(writes()).toHaveLength(1));
  await screen.findByText(/未受理/);
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('textbox', { name: SKIP_LABEL })).toBeNull();
  postError = null;
  fireEvent.click(screen.getByRole('button', { name: '刷新后重新核对选项' }));
  await ready();
  const dialog = await edit();
  expect((within(dialog).getByRole('textbox', { name: SKIP_LABEL }) as HTMLInputElement).value).toBe('7');
  expect((within(dialog).getByRole('checkbox', { name: HEADER_LABEL }) as HTMLInputElement).checked).toBe(false);
  expect(writes()).toHaveLength(1);
});

it('ignores a delayed old-version row acceptance instead of attaching its task or preview to the next version', async () => {
  holdPost = deferred<{ job_id: unknown } | null>();
  mount(); await ready(); confirm(await review('1', true));
  await waitFor(() => expect(writes()).toHaveLength(1));
  await changeVersion(OTHER); await ready(OTHER);
  const pending = holdPost;
  if (!pending) throw new Error('Missing delayed owned row receipt');
  await act(async () => { pending.resolve({ job_id: JOB }); await pending.promise; });
  expect(screen.queryByRole('link', { name: '在任务中心查看重新解析进度' })).toBeNull();
  expect(screen.queryByRole('button', { name: '查看本次预览' })).toBeNull();
  expect(screen.queryByText(new RegExp(JOB))).toBeNull();
  expect(writes()).toHaveLength(1);
});
