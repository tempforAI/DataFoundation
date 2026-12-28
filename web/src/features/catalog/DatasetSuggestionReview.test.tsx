import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, RouterProvider, Routes, useLocation } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import { createAppRouter } from '../../app/router';
import { SessionProvider } from '../../app/session';
import type { Me } from '../../app/session';
import { Dataset } from './Dataset';
import { Suggestions } from './Suggestions';

type Suggestion = components['schemas']['SuggestionOut'];
type SuggestionsResponse = components['schemas']['Suggestions'];
type DatasetDetail = components['schemas']['DatasetDetail'];
type BatchOut = components['schemas']['BatchOut'];
type Decision = components['schemas']['DecisionBody'];
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));

const DATASET = '00000000-0000-4000-8000-000000000100';
const OTHER = '00000000-0000-4000-8000-000000000101';
const FIRST = '/catalog/suggestions?dataset_id=' + DATASET + '&status=pending&limit=50';
const SECOND = FIRST + '&offset=50';
const GLOBAL = '/catalog/suggestions?status=pending&limit=50';
function suggestion(index: number, values: Partial<Suggestion> = {}): Suggestion {
  return {
    id: '00000000-0000-4000-8000-' + String(index + 1000).padStart(12, '0'),
    dataset: { id: DATASET, name: 'raw.orders' }, column_name: null, field: 'label',
    current_value: '原合成名称', suggested_value: '建议名称' + String(index),
    source: 'rule', confidence: 1, evidence: '公开普通文本合成建议', status: 'pending',
    created_at: '2026-12-24T00:00:00Z', ...values,
  };
}
function member(): Me {
  return {
    user: { id: 'review-user', name: '合成成员', email: 'review@example.invalid', identity: 'member' },
    tenant: { id: 'review-tenant', name: '合成机构' },
    features: ['df.catalog.view', 'df.dataset.manage'],
    deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function detail(id = DATASET): DatasetDetail {
  const name = id === DATASET ? 'orders' : 'returns';
  return {
    id, space: 'raw', name, full_name: 'raw.' + name, label: '原合成名称', description: '原合成说明',
    row_meaning: '每行一笔合成订单', kind: 'lake', storage: 'file_snapshot', origin: 'upload',
    api_only: false, source: null, owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成成员' },
    primary_key: [], required_filters: [], row_estimate: 1, large_table: false,
    freshness: { last_loaded_at: null, last_snapshot_id: null, stale: false }, quality_status: 'unknown',
    schema_drift: null, upstream_deleted: false, my_actions: ['discover', 'manage'],
    policy_version: null, source_config_version: null, columns: [],
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  };
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

let items: Suggestion[];
let currentDetail: DatasetDetail;
let holdNextGet: boolean;
let heldGet: ReturnType<typeof deferred<SuggestionsResponse>> | null;
let plans: BatchOut[];
let unexpected: string[];
let readOverride: ((path: string) => Promise<SuggestionsResponse> | undefined) | null;

function pageResponse(datasetId: string | null, offset: number): SuggestionsResponse {
  const pending = items.filter(item => item.status === 'pending' && (datasetId === null || item.dataset.id === datasetId));
  return { items: pending.slice(offset, offset + 50).map(item => ({ ...item, dataset: { ...item.dataset } })), total: pending.length };
}
function applied(id: string, op: 'accept' | 'reject', value?: unknown): Suggestion {
  const item = items.find(row => row.id === id);
  if (!item) throw new Error('Only an existing synthetic suggestion may be decided');
  item.status = op === 'accept' ? 'accepted' : 'rejected';
  if (op === 'accept') {
    const next = value === undefined ? item.suggested_value : value;
    if (item.dataset.id === DATASET && item.column_name === null && typeof next === 'string') {
      if (item.field === 'label') currentDetail = { ...currentDetail, label: next };
      if (item.field === 'description') currentDetail = { ...currentDetail, description: next };
      if (item.field === 'row_meaning') currentDetail = { ...currentDetail, row_meaning: next };
    }
  }
  return { ...item, dataset: { ...item.dataset } };
}
function writes(): [string, string, RequestOptions?][] {
  return fake.request.mock.calls.filter(([method]) => method !== 'GET');
}
function suggestionReads(): string[] {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path.startsWith('/catalog/suggestions?')).map(([, path]) => path);
}

beforeEach(() => {
  items = [suggestion(1), suggestion(2, { field: 'description', suggested_value: '建议合成说明' }), suggestion(3, { column_name: 'notes', field: 'description', suggested_value: '建议字段说明' })];
  currentDetail = detail(); holdNextGet = false; heldGet = null; plans = []; unexpected = []; readOverride = null;
  fake.request.mockReset().mockImplementation(async (method, path, options) => {
    if (method === 'GET') {
      if (path === '/me') return member();
      if (path === '/jobs?mine=true&status=running&limit=1') return { items: [], total: 0 };
      if (path === '/notifications?unread=true&limit=1') return { items: [], total: 0, unread_count: 0 };
      if (path === '/datasets/' + DATASET) return { ...currentDetail, columns: [...currentDetail.columns] };
      if (path === '/datasets/' + OTHER) return detail(OTHER);
      if (path.startsWith('/catalog/suggestions?')) {
        const params = new URLSearchParams(path.slice(path.indexOf('?') + 1));
        const known = [...params.keys()].every(key => ['dataset_id', 'status', 'limit', 'offset'].includes(key));
        const datasetId = params.get('dataset_id');
        if (!known || params.get('status') !== 'pending' || params.get('limit') !== '50' ||
          params.getAll('dataset_id').length > 1 || (datasetId !== null && datasetId !== DATASET && datasetId !== OTHER)) {
          unexpected.push(method + ' ' + path);
          throw new Error('Unexpected synthetic suggestion scope');
        }
        const override = readOverride?.(path);
        if (override !== undefined) return override;
        const response = pageResponse(datasetId, Number(params.get('offset') ?? '0'));
        if (holdNextGet && datasetId !== null) {
          holdNextGet = false; heldGet = deferred<SuggestionsResponse>(); return heldGet.promise;
        }
        return response;
      }
    }
    if (method === 'POST' && path === '/catalog/suggestions/decide') {
      const body = options?.body as { decisions: Decision[] };
      if (!Array.isArray(body?.decisions) || body.decisions.length === 0) throw new Error('Missing explicit synthetic decisions');
      for (const decision of body.decisions) {
        const item = items.find(row => row.id === decision.id && row.status === 'pending');
        if (!item || item.dataset.id !== DATASET && item.dataset.id !== OTHER) throw new Error('Unexpected synthetic decision');
      }
      const response = plans.shift() ?? { applied: body.decisions.map(value => value.id), failed: [] };
      for (const id of response.applied) {
        const decision = body.decisions.find(value => value.id === id);
        if (decision) applied(id, decision.op, decision.value);
      }
      return response;
    }
    if (method === 'POST') {
      const match = /^\/catalog\/suggestions\/([^/]+)\/(accept|reject)$/.exec(path);
      const id = match?.[1], op = match?.[2];
      if (id && (op === 'accept' || op === 'reject')) {
        const body = options?.body as { value?: unknown } | undefined;
        return applied(id, op, body?.value);
      }
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Unexpected request outside this synthetic review scenario');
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
    path === '/catalog/suggestions/decide' || /^\/catalog\/suggestions\/[0-9a-f-]+\/(accept|reject)$/.test(path)
  ))).toBe(true);
  vi.unstubAllGlobals();
});

function Tools(): ReactElement {
  const location = useLocation();
  return <>
    <output data-testid="suggestion-route">{location.pathname + location.search}</output>
    <Link to={'/catalog/suggestions?dataset_id=' + OTHER}>另一数据集建议</Link>
    <Link to={'/catalog/suggestions?dataset_id=' + DATASET}>订单建议</Link>
  </>;
}
function mount(entry = '/catalog/suggestions?dataset_id=' + DATASET): void {
  render(<SessionProvider><MemoryRouter initialEntries={[entry]}>
    <Tools />
    <Routes>
      <Route path="/datasets/:id" element={<Dataset />} />
      <Route path="/catalog/suggestions" element={<Suggestions />} />
    </Routes>
  </MemoryRouter></SessionProvider>);
}
async function ready(): Promise<void> {
  await screen.findByRole('heading', { name: '本表编目建议' });
  await screen.findByRole('checkbox', { name: '选择建议 ' + suggestion(1).id });
}
function select(id: string): void {
  fireEvent.click(screen.getByRole('checkbox', { name: '选择建议 ' + id }));
}
function row(id: string): HTMLElement {
  const result = screen.getByRole('checkbox', { name: '选择建议 ' + id }).closest('li');
  if (!(result instanceof HTMLElement)) throw new Error('Synthetic suggestion row was not rendered');
  return result;
}
async function dialog(title: string): Promise<HTMLElement> {
  return await screen.findByRole('dialog', { name: title });
}
function confirm(target: HTMLElement): void {
  fireEvent.click(within(target).getByRole('button', { name: '确认提交' }));
}
function report(): HTMLElement {
  return screen.getByRole('status', { name: '本次处理结果' });
}
async function edit(id: string): Promise<HTMLElement> {
  fireEvent.click(within(row(id)).getByRole('button', { name: '修改后采纳' }));
  return await dialog('确认修改后采纳');
}

it('completes ordinary text review through the production router, then reads the changed detail', async () => {
  const previous = window.location.pathname + window.location.search + window.location.hash;
  window.history.replaceState(null, '', '/app/datasets/' + DATASET);
  const router = createAppRouter();
  const page = render(<RouterProvider router={router} />);
  try {
    const link = await screen.findByRole('link', { name: '查看建议' });
    expect(link.getAttribute('href')).toBe('/app/catalog/suggestions?dataset_id=' + DATASET);
    expect(writes()).toHaveLength(0);
    fireEvent.click(link);
    await ready();
    expect(window.location.pathname + window.location.search).toBe('/app/catalog/suggestions?dataset_id=' + DATASET);
    const editor = await edit(suggestion(1).id);
    fireEvent.change(within(editor).getByRole('textbox', { name: '修改建议 ' + suggestion(1).id }), { target: { value: '团队订单' } });
    expect(writes()).toHaveLength(0);
    confirm(editor);
    await screen.findByText('本次处理结果', { exact: true });
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0]).toEqual(['POST', '/catalog/suggestions/' + suggestion(1).id + '/accept', { body: { value: '团队订单' } }]);
    await waitFor(() => expect(suggestionReads()).toHaveLength(2));
    fireEvent.click(screen.getByRole('link', { name: '返回数据集详情' }));
    await screen.findByRole('heading', { name: 'raw.orders' });
    expect(await screen.findByText('团队订单', { exact: true })).toBeTruthy();
    expect(window.location.pathname).toBe('/app/datasets/' + DATASET);
    expect(fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/datasets/' + DATASET)).toHaveLength(2);
    expect(suggestionReads()).toEqual([FIRST, FIRST]);
  } finally {
    page.unmount(); router.dispose(); window.history.replaceState(null, '', previous);
  }
});

it('cancels an edited ordinary suggestion without sending any mutation', async () => {
  mount(); await ready();
  const editor = await edit(suggestion(1).id);
  fireEvent.change(within(editor).getByRole('textbox', { name: '修改建议 ' + suggestion(1).id }), { target: { value: '未确认内容' } });
  expect(writes()).toHaveLength(0);
  fireEvent.click(within(editor).getByRole('button', { name: /^返\s*回$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认修改后采纳' })).toBeNull());
  expect(writes()).toHaveLength(0);
  expect(currentDetail.label).toBe('原合成名称');
});

it('shows partial batch outcomes, freezes the stale page, then retries only the human-selected pending failure', async () => {
  mount(); await ready();
  const first = suggestion(1).id, second = suggestion(2).id, third = suggestion(3).id;
  for (const id of [first, second, third]) select(id);
  fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
  const confirmation = await dialog('确认采纳所选建议');
  expect(writes()).toHaveLength(0);
  plans.push({ applied: [first, second], failed: [{ id: third, code: 'version_conflict' }] });
  holdNextGet = true;
  confirm(confirmation);
  await screen.findByText('本次处理结果', { exact: true });
  await waitFor(() => expect(heldGet).not.toBeNull());
  expect(writes()).toHaveLength(1);
  expect(writes()[0]?.[2]?.body).toEqual({ decisions: [{ id: first, op: 'accept' }, { id: second, op: 'accept' }, { id: third, op: 'accept' }] });
  const summary = report().textContent ?? '';
  expect(summary).toContain(first); expect(summary).toContain(second); expect(summary).toContain(third);
  expect(summary).toContain('成功'); expect(summary).toContain('未处理');
  expect(summary).not.toContain('version_conflict');
  for (const [id, outcome] of [[first, '成功'], [second, '成功'], [third, '未处理']] as const) {
    const reportRow = within(report()).getAllByRole('listitem').find(item => item.textContent?.includes(id));
    if (!reportRow) throw new Error('Missing outcome for a submitted ordinary suggestion');
    expect(within(reportRow).getByText(outcome, { exact: true })).toBeTruthy();
    if (id === third) expect(within(reportRow).getByText('原建议依据已更新，请重新核对当前值。')).toBeTruthy();
  }
  expect(screen.queryAllByRole('checkbox', { name: /^选择建议 / }).every(box => (box as HTMLInputElement).disabled)).toBe(true);
  expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
  expect(writes()).toHaveLength(1);
  const delayed = heldGet;
  if (!delayed) throw new Error('The deliberate pending refresh was not observed');
  await act(async () => { delayed.resolve(pageResponse(DATASET, 0)); });
  await screen.findByRole('checkbox', { name: '选择建议 ' + third });
  expect(screen.queryByRole('checkbox', { name: '选择建议 ' + first })).toBeNull();
  expect(screen.queryByRole('checkbox', { name: '选择建议 ' + second })).toBeNull();
  expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
  expect(report().textContent).toContain('未处理');
  expect(writes()).toHaveLength(1);
  select(third);
  fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
  confirm(await dialog('确认采纳所选建议'));
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(writes()[1]?.[2]?.body).toEqual({ decisions: [{ id: third, op: 'accept' }] });
  expect(items.every(item => item.status === 'accepted')).toBe(true);
});

it('requires a second confirmation for a batch and sends nothing after cancelling it', async () => {
  mount(); await ready(); select(suggestion(1).id); select(suggestion(2).id);
  fireEvent.click(screen.getByRole('button', { name: '驳回所选建议' }));
  const confirmation = await dialog('确认驳回所选建议');
  expect(writes()).toHaveLength(0);
  fireEvent.click(within(confirmation).getByRole('button', { name: /^返\s*回$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '确认驳回所选建议' })).toBeNull());
  expect(writes()).toHaveLength(0);
  expect(items.every(item => item.status === 'pending')).toBe(true);
});

it('rejects only the explicitly confirmed selected ordinary text rows', async () => {
  mount(); await ready(); select(suggestion(1).id); select(suggestion(2).id);
  fireEvent.click(screen.getByRole('button', { name: '驳回所选建议' }));
  confirm(await dialog('确认驳回所选建议'));
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0]?.[2]?.body).toEqual({ decisions: [{ id: suggestion(1).id, op: 'reject' }, { id: suggestion(2).id, op: 'reject' }] });
  expect(items[2]?.status).toBe('pending');
});

it('does not automatically resend an item whose successful HTTP response omits its outcome', async () => {
  mount(); await ready(); const first = suggestion(1).id, second = suggestion(2).id;
  select(first); select(second);
  plans.push({ applied: [first], failed: [] });
  fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
  confirm(await dialog('确认采纳所选建议'));
  await screen.findByText('本次处理结果', { exact: true });
  await waitFor(() => expect(suggestionReads()).toHaveLength(2));
  expect(report().textContent).toContain(first); expect(report().textContent).toContain(second);
  expect(report().textContent).toContain('成功'); expect(report().textContent).toContain('结果未知');
  expect(writes()).toHaveLength(1);
  expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
});

it('clears old selection on the fixed fifty-row page change and uses the scoped offset', async () => {
  items = Array.from({ length: 51 }, (_, index) => suggestion(index + 1));
  mount(); await ready(); select(suggestion(1).id);
  fireEvent.click(screen.getByTitle('2'));
  await screen.findByRole('checkbox', { name: '选择建议 ' + suggestion(51).id });
  expect(screen.queryByRole('checkbox', { name: '选择建议 ' + suggestion(1).id })).toBeNull();
  expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
  expect(suggestionReads()).toEqual([FIRST, SECOND]);
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByTitle('1'));
  await screen.findByRole('checkbox', { name: '选择建议 ' + suggestion(1).id });
  expect((screen.getByRole('checkbox', { name: '选择建议 ' + suggestion(1).id }) as HTMLInputElement).checked).toBe(false);
  expect(suggestionReads()).toEqual([FIRST, SECOND, FIRST]);
});

it('keeps a cached first page frozen when a shrinking second page redirects to a delayed new first-page response', async () => {
  items = Array.from({ length: 51 }, (_, index) => suggestion(index + 1));
  mount(); await ready(); select(suggestion(1).id);
  const fresh = deferred<SuggestionsResponse>();
  let redirected = false;
  items = items.map(item => item.id === suggestion(51).id ? item : { ...item, status: 'accepted' });
  readOverride = path => {
    if (path === SECOND) return Promise.resolve({ items: [], total: 1 });
    if (path === FIRST) { redirected = true; return fresh.promise; }
    return undefined;
  };
  fireEvent.click(screen.getByTitle('2'));
  await waitFor(() => expect(redirected).toBe(true));
  const old = screen.queryByRole('checkbox', { name: '选择建议 ' + suggestion(1).id });
  expect(old === null || (old as HTMLInputElement).disabled).toBe(true);
  expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
  expect(writes()).toHaveLength(0);
  await act(async () => { fresh.resolve(pageResponse(DATASET, 0)); });
  const current = await screen.findByRole('checkbox', { name: '选择建议 ' + suggestion(51).id });
  expect((current as HTMLInputElement).disabled).toBe(false);
  expect(screen.queryByRole('checkbox', { name: '选择建议 ' + suggestion(1).id })).toBeNull();
  expect(suggestionReads()).toEqual([FIRST, SECOND, FIRST]);
  expect(writes()).toHaveLength(0);
});

it('clears old selection without replay when changing the dataset scope', async () => {
  items.push(suggestion(90, { dataset: { id: OTHER, name: 'raw.returns' } }));
  mount(); await ready(); select(suggestion(1).id);
  fireEvent.click(screen.getByRole('link', { name: '另一数据集建议' }));
  await screen.findByRole('checkbox', { name: '选择建议 ' + suggestion(90).id });
  expect(screen.queryByRole('dialog', { name: '确认采纳所选建议' })).toBeNull();
  expect(screen.queryByRole('checkbox', { name: '选择建议 ' + suggestion(1).id })).toBeNull();
  expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
  expect(suggestionReads()).toEqual([FIRST, '/catalog/suggestions?dataset_id=' + OTHER + '&status=pending&limit=50']);
  expect(writes()).toHaveLength(0);
});

it.each([
  ['empty', 'dataset_id='],
  ['malformed', 'dataset_id=not-a-dataset'],
  ['duplicate', 'dataset_id=' + DATASET + '&dataset_id=' + OTHER],
])('refuses the %s dataset scope without falling back to a global read', async (_name, query) => {
  mount('/catalog/suggestions?' + query);
  await screen.findByText('本表范围无效', { exact: true });
  expect(suggestionReads()).toEqual([]);
  expect(writes()).toHaveLength(0);
});

it.each([
  ['sensitivity', { field: 'sensitivity', suggested_value: 'internal' }],
  ['semantic type', { field: 'semantic_type', suggested_value: 'category' }],
  ['structured value', { field: 'label', suggested_value: { label: '结构化值' } }],
  ['column row meaning', { field: 'row_meaning', column_name: 'notes', suggested_value: '列不是表行含义' }],
] satisfies [string, Partial<Suggestion>][])('keeps %s outside ordinary-text editing and batch decisions', async (_name, values) => {
  items = [suggestion(1, values)];
  mount();
  await screen.findByRole('heading', { name: '本表编目建议' });
  await waitFor(() => expect(suggestionReads()).toEqual([FIRST]));
  await screen.findByText('公开普通文本合成建议', { exact: true });
  expect(screen.queryByRole('checkbox', { name: '选择建议 ' + suggestion(1).id })).toBeNull();
  expect(screen.queryByRole('button', { name: '修改后采纳' })).toBeNull();
  expect(writes()).toHaveLength(0);
});

it.each([
  ['table label', { field: 'label', column_name: null }, 50],
  ['table description', { field: 'description', column_name: null }, 1000],
  ['column description', { field: 'description', column_name: 'notes' }, 500],
  ['table row meaning', { field: 'row_meaning', column_name: null }, 60],
] satisfies [string, Partial<Suggestion>, number][])('enforces the actual codepoint limit for %s without rewriting the submitted value', async (_name, values, limit) => {
  items = [suggestion(1, values)];
  mount(); await ready();
  const editor = await edit(suggestion(1).id);
  const input = within(editor).getByRole('textbox', { name: '修改建议 ' + suggestion(1).id });
  const valid = '😀'.repeat(limit), overlong = valid + '😀';
  fireEvent.change(input, { target: { value: overlong } });
  expect((input as HTMLTextAreaElement).value).toBe(overlong);
  expect((within(editor).getByRole('button', { name: '确认提交' }) as HTMLButtonElement).disabled).toBe(true);
  expect(writes()).toHaveLength(0);
  fireEvent.change(input, { target: { value: valid } });
  expect((within(editor).getByRole('button', { name: '确认提交' }) as HTMLButtonElement).disabled).toBe(false);
  confirm(editor);
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0]).toEqual(['POST', '/catalog/suggestions/' + suggestion(1).id + '/accept', { body: { value: valid } }]);
});

it('keeps the original no-scope global request and single-item confirmation behavior', async () => {
  mount('/catalog/suggestions');
  await screen.findByRole('heading', { name: '编目建议' });
  await screen.findAllByText('raw.orders', { exact: true });
  expect(suggestionReads()).toEqual([GLOBAL]);
  expect(screen.queryByRole('heading', { name: '本表编目建议' })).toBeNull();
  const listRows = screen.getAllByRole('listitem').filter(value => within(value).queryByRole('button', { name: /^采\s*纳$/ }));
  const first = listRows[0];
  if (!first) throw new Error('Original ordinary global suggestion row was not rendered');
  fireEvent.click(within(first).getByRole('button', { name: /^采\s*纳$/ }));
  const confirmation = await screen.findByRole('dialog', { name: '确认采纳建议' });
  expect(writes()).toHaveLength(0);
  fireEvent.click(within(confirmation).getByRole('button', { name: /^确\s*认$/ }));
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0]).toEqual(['POST', '/catalog/suggestions/' + suggestion(1).id + '/accept']);
  await waitFor(() => expect(suggestionReads()).toEqual([GLOBAL, GLOBAL]));
});
