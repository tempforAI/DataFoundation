import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { SourceObjects } from './SourceObjects';
import type { Source } from './types';

type ObjectRow = components['schemas']['SourceObject'];
type ObjectList = components['schemas']['SourceObjects'];
const mock = vi.hoisted(() => ({ request: vi.fn<(method: string, path: string) => Promise<unknown>>() }));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: mock.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: { features: [] } }) }));

const source: Source = {
  id: '00000000-0000-4000-8000-000000000100', key: 'source', name: '普通合成源',
  type: 'postgresql', description: '', config: {}, config_redacted: false, credentials: {},
  config_version: 3, allow_actions: false, max_concurrency: 2, query_timeout_seconds: 30,
  lifecycle: 'enabled', owner: { id: '00000000-0000-4000-8000-000000000200', name: '合成成员' },
  connectivity: { status: 'ok', category: '', checked_at: null, config_version_tested: 3, needs_retest: false },
  discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: 2, truncated: false },
  network: {}, my_actions: ['discover'], created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
};
const base = '/sources/' + source.id + '/objects?';
const discovery: ObjectList['discovery'] = {
  id: '00000000-0000-4000-8000-000000000300', seq: 2, finished_at: '2026-12-24T00:00:00Z', truncated: false, diff: {},
};
function objectRow(index: number, name: string, kind: string = 'table'): ObjectRow {
  return {
    id: '00000000-0000-4000-8001-' + String(index).padStart(12, '0'),
    schema_name: 'public', object_name: name, object_kind: kind,
    primary_key: [], comment: '', hidden: false, columns: [],
  };
}
let rows: ObjectRow[];
beforeEach(() => {
  rows = [];
  mock.request.mockReset().mockImplementation(async (method, path) => {
    if (method !== 'GET' || !path.startsWith(base)) throw new Error('Unexpected synthetic object read');
    const params = new URLSearchParams(path.slice(base.length));
    const q = (params.get('q') ?? '').toLowerCase();
    const kind = params.get('kind');
    const matching = rows.filter(row => (!kind || row.object_kind === kind) &&
      (row.schema_name + '.' + row.object_name).toLowerCase().includes(q));
    const offset = Number(params.get('offset'));
    const limit = Number(params.get('limit'));
    const page: ObjectList = { discovery, items: matching.slice(offset, offset + limit), total: matching.length };
    return page;
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
function show(): void {
  render(<MemoryRouter><SourceObjects source={source} manages={false} /></MemoryRouter>);
}
function paths(): string[] {
  return mock.request.mock.calls.map(([method, path]) => {
    expect(method).toBe('GET');
    return path;
  });
}
function rowFor(name: string): HTMLElement {
  const row = screen.getByRole('cell', { name }).closest('tr');
  if (!row) throw new Error('Synthetic object row was not rendered');
  return row;
}

it('uses server object kind and keyword filters while resetting the visible page', async () => {
  rows = [
    ...Array.from({ length: 21 }, (_, i) => objectRow(i + 1, 'orders_' + String(i + 1).padStart(2, '0'))),
    objectRow(22, 'orders_summary', 'view'),
  ];
  show();
  expect(await screen.findByText('orders_01')).toBeTruthy();
  expect(screen.getByText('共 22 个对象')).toBeTruthy();
  const input = screen.getByLabelText('搜索对象');
  fireEvent.change(input, { target: { value: 'orders' } });
  fireEvent.keyDown(input, { key: 'Enter', code: 'Enter', keyCode: 13 });
  await screen.findByText('orders_01');
  fireEvent.click(screen.getByTitle('2'));
  expect(await screen.findByText('orders_21')).toBeTruthy();
  expect(screen.getByText('orders_summary')).toBeTruthy();
  fireEvent.mouseDown(screen.getByRole('combobox', { name: '对象类型筛选' }));
  fireEvent.click(await screen.findByRole('option', { name: '视图' }));
  expect(await screen.findByText('共 1 个对象')).toBeTruthy();
  expect(screen.getByText('orders_summary')).toBeTruthy();
  expect(paths()).toEqual([
    base + 'q=&include=columns&limit=20&offset=0',
    base + 'q=orders&include=columns&limit=20&offset=0',
    base + 'q=orders&include=columns&limit=20&offset=20',
    base + 'q=orders&include=columns&limit=20&offset=0&kind=view',
  ]);
});

it('shows returned size and key metadata and marks unknown column types without extra reads', async () => {
  rows = [
    { ...objectRow(1, 'orders_metadata'), row_estimate: 0, bytes_estimate: 100000, primary_key: ['id'],
      columns: [
        { ordinal: 1, name: 'id', native_type: 'int8', logical_type: 'integer', nullable: false, comment: '合成编号', inferred: false },
        { ordinal: 2, name: 'position', native_type: 'point', logical_type: 'unknown', nullable: true, comment: '合成坐标', inferred: true },
      ],
    },
    objectRow(2, 'orders_unestimated'),
  ];
  show();
  await screen.findByText('orders_metadata');
  for (const title of ['预估行数', '预估体积（字节）', '主键']) {
    expect(screen.getByRole('columnheader', { name: title })).toBeTruthy();
  }
  const known = within(rowFor('orders_metadata'));
  expect(known.getByRole('cell', { name: '0' })).toBeTruthy();
  expect(known.getByRole('cell', { name: '100000' })).toBeTruthy();
  expect(known.getByRole('cell', { name: 'id' })).toBeTruthy();
  const missing = within(rowFor('orders_unestimated'));
  expect(missing.getAllByText('未提供')).toHaveLength(2);
  expect(missing.getByText('—')).toBeTruthy();
  fireEvent.click(known.getByRole('button', { name: /^字\s*段$/ }));
  const dialog = within(await screen.findByRole('dialog', { name: 'public.orders_metadata' }));
  expect(dialog.getByRole('columnheader', { name: '可空' })).toBeTruthy();
  expect(dialog.getByRole('columnheader', { name: '推断类型' })).toBeTruthy();
  expect(dialog.getByText('合成编号')).toBeTruthy();
  expect(dialog.getAllByText('否')).toHaveLength(2);
  expect(dialog.getByText('point')).toBeTruthy();
  expect(dialog.getByText('unknown')).toBeTruthy();
  expect(dialog.getByText('类型未识别')).toBeTruthy();
  expect(dialog.getByText('合成坐标')).toBeTruthy();
  expect(dialog.getAllByText('是')).toHaveLength(2);
  expect(paths()).toEqual([base + 'q=&include=columns&limit=20&offset=0']);
});
