import { cleanup, render, screen } from '@testing-library/react';
import { Space } from 'antd';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { renderQueryResultPanel } from './QueryResultPanel';
import { exportAllowed } from './model';
import type { QueryResponse } from './model';

const QUERY_ID = '00000000-0000-4000-8000-000000000601';
const NEXT_QUERY_ID = '00000000-0000-4000-8000-000000000602';
const timezone = 'Asia/Shanghai';
const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
const writeText = vi.fn<(text: string) => Promise<void>>();
const network = vi.fn<() => Promise<never>>();
const onPageChange = vi.fn<(page: number) => void>();
const onNotice = vi.fn<(message: string) => void>();

type Supplied = {
  actions: Map<string, string[]>;
  worker: boolean;
  busy: boolean;
  error: unknown;
  maxRows: number | undefined;
};

const sizes = [
  { size: 'small', count: 2 },
  { size: 'large', count: 201 },
] as const;
const knownCases = sizes.flatMap(size => (['rows', 'bytes'] as const)
  .map(reason => ({ ...size, reason })));

function fixture(count = 2): QueryResponse {
  return {
    query_id: QUERY_ID,
    columns: [
      { name: 'label', type: 'VARCHAR', masked: false },
      { name: 'contact', type: 'VARCHAR', masked: true },
    ],
    rows: Array.from({ length: count }, (_, index) => [
      '普通已返回行-' + String(index + 1).padStart(3, '0'),
      '138****0011',
    ]),
    row_count: count,
    elapsed_ms: 17,
    truncated: true,
    truncated_by: 'rows',
    applied: {
      summary: '已返回投影：contact 已脱敏。',
      filtered: false,
      datasets: [
        { name: 'demo.alpha', row_filtered: false, masked_columns: ['contact'] },
        { name: 'demo.beta', row_filtered: false, masked_columns: [] },
      ],
    },
  };
}

function supplied(overrides: Partial<Supplied> = {}): Supplied {
  return {
    actions: new Map<string, string[]>([
      ['demo.alpha', ['discover', 'query', 'export']],
      ['demo.beta', ['discover', 'query', 'export']],
    ]),
    worker: true,
    busy: false,
    error: null,
    maxRows: 12_345,
    ...overrides,
  };
}

// This is a display-only copy of the existing caller's supplied eligibility gate.
// It does not query a permissions service or prove authorization for a real user.
function presentation(result: QueryResponse, evidence: Supplied = supplied()): ReactElement {
  const canExport = exportAllowed(result, evidence.actions, evidence.worker);
  const cap = canExport && !evidence.busy && evidence.error === null ? evidence.maxRows : undefined;
  const extra = cap === undefined ? {} : { exportMaxRows: cap };
  const props = {
    result, timezone, page: 1, onPageChange, onNotice, ...extra,
  };
  // Passing a constructed object keeps this test collectible on the original
  // renderer that does not yet declare the additional optional field.
  return <Space direction="vertical">{renderQueryResultPanel(props)}</Space>;
}

function message(reason: 'rows' | 'bytes', count: number): string {
  return reason === 'bytes'
    ? '结果体积超限，仅显示前 ' + count + ' 行。'
    : '结果超限，仅显示前 ' + count + ' 行。';
}

function hint(cap: number): string {
  return '可在工具栏导出，最多 ' + cap.toLocaleString('zh-CN') + ' 行。';
}

function assertNoHint(): void {
  expect(screen.queryByText(/^可在工具栏导出，最多 /)).toBeNull();
  expect(document.body.textContent).not.toContain('可在工具栏导出');
  expect(screen.queryByRole('button', { name: /导出/ })).toBeNull();
}

function assertKnown(result: QueryResponse, reason: 'rows' | 'bytes', cap: number): void {
  const warning = screen.getByText(message(reason, result.row_count)).closest('.ant-alert');
  expect(warning?.classList.contains('ant-alert-warning')).toBe(true);
  const advice = screen.getByText(hint(cap));
  expect(warning?.contains(advice)).toBe(true);
  expect(warning?.textContent).not.toMatch(/完整|全部导出|MiB|字节上限/);
  expect(screen.getByText(result.applied.summary)).toBeTruthy();
  expect(screen.getByText('查询编号：' + result.query_id)).toBeTruthy();
  expect(screen.queryByRole('button', { name: /导出/ })).toBeNull();
}

beforeEach(() => {
  writeText.mockReset().mockResolvedValue(undefined);
  network.mockReset().mockImplementation(async () => { throw new Error('The result display must not request data'); });
  onPageChange.mockReset();
  onNotice.mockReset();
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  vi.stubGlobal('fetch', network);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});

afterEach(() => {
  try {
    expect(network).not.toHaveBeenCalled();
    expect(writeText).not.toHaveBeenCalled();
    expect(onPageChange).not.toHaveBeenCalled();
    expect(onNotice).not.toHaveBeenCalled();
  } finally {
    cleanup();
    if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor);
    else Reflect.deleteProperty(navigator, 'clipboard');
    vi.unstubAllGlobals();
  }
});

it.each(knownCases)('shows the actual supplied row cap beside the $reason warning for a $size result', ({ count, reason }) => {
  const result = { ...fixture(count), truncated_by: reason };
  render(presentation(result));
  assertKnown(result, reason, 12_345);
  expect(screen.getByText('仅显示 ' + count + ' 行 · 17 ms')).toBeTruthy();
  expect(screen.getAllByText('138****0011').length).toBeGreaterThan(0);
  expect(screen.queryByText('1,000,000')).toBeNull();
});

it.each([
  { cap: 1, label: 'one' },
  { cap: 12_345, label: 'grouped' },
  { cap: 250_000, label: 'larger' },
])('uses the returned $label limit without promising a complete export', ({ cap }) => {
  const result = fixture();
  const view = render(presentation(result, supplied({ maxRows: cap })));
  assertKnown(result, 'rows', cap);
  const large = fixture(201);
  view.rerender(presentation(large, supplied({ maxRows: cap })));
  assertKnown(large, 'rows', cap);
  expect(document.body.textContent).not.toContain('完整导出');
  expect(document.body.textContent).not.toContain('32 MiB');
});

it('withholds advice for absent or invalid supplied limits in both result branches', () => {
  const limits = [undefined, 0, -1, 0.5, Number.NaN, Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY, Number.MAX_SAFE_INTEGER + 1];
  const view = render(presentation(fixture(), supplied({ maxRows: undefined })));
  for (const cap of limits) {
    const first = fixture();
    view.rerender(presentation(first, supplied({ maxRows: cap })));
    expect(screen.getByText(message('rows', first.row_count))).toBeTruthy();
    assertNoHint();
    const large = { ...fixture(201), truncated_by: 'bytes' as const };
    view.rerender(presentation(large, supplied({ maxRows: cap })));
    expect(screen.getByText(message('bytes', large.row_count))).toBeTruthy();
    assertNoHint();
  }
});

const unknownReasons = [
  { size: 'small', count: 2, reasonLabel: 'null', reason: null },
  { size: 'large', count: 201, reasonLabel: 'missing', reason: undefined },
  { size: 'large', count: 201, reasonLabel: 'unknown', reason: 'future' },
];

it.each(unknownReasons)('keeps an unclassified $reasonLabel cause neutral for a $size result', ({ count, reason }) => {
  // A synthetic wire-level omission or future enum is not relabelled as rows.
  const result = Object.assign(fixture(count), { truncated_by: reason });
  if (reason === undefined) {
    expect(Reflect.deleteProperty(result, 'truncated_by')).toBe(true);
    expect(Object.hasOwn(result, 'truncated_by')).toBe(false);
  }
  render(presentation(result));
  expect(screen.getByText('结果已截断，仅显示前 ' + count + ' 行。')).toBeTruthy();
  expect(screen.queryByText(message('rows', count))).toBeNull();
  expect(screen.queryByText(message('bytes', count))).toBeNull();
  expect(screen.getByText('仅显示 ' + count + ' 行 · 17 ms')).toBeTruthy();
  assertNoHint();
});

it.each(sizes)('does not add advice to an untruncated $size result', ({ count }) => {
  const result = { ...fixture(count), truncated: false, truncated_by: null };
  const view = render(presentation(result));
  function assertUntruncated(): void {
    expect(screen.getByText('共 ' + count + ' 行 · 17 ms')).toBeTruthy();
    expect(screen.queryByText(message('rows', count))).toBeNull();
    expect(screen.queryByText(message('bytes', count))).toBeNull();
    assertNoHint();
  }
  assertUntruncated();
  view.rerender(presentation({ ...result, truncated_by: 'bytes' }));
  assertUntruncated();
});

it('does not treat truthy or missing wire flags as confirmed truncation', () => {
  const view = render(presentation(Object.assign(fixture(), { truncated: null })));
  for (const value of [1, 'true', null, undefined]) {
    view.rerender(presentation(Object.assign(fixture(), { truncated: value })));
    assertNoHint();
    view.rerender(presentation(Object.assign(fixture(201), { truncated: value })));
    assertNoHint();
  }
});

it('withholds advice when the returned count is not a known nonnegative safe integer', () => {
  const view = render(presentation(Object.assign(fixture(), { row_count: null })));
  for (const count of [-1, 1.5, Number.NaN, Number.POSITIVE_INFINITY, Number.MAX_SAFE_INTEGER + 1, null]) {
    view.rerender(presentation(Object.assign(fixture(), { row_count: count })));
    assertNoHint();
    view.rerender(presentation(Object.assign(fixture(201), { row_count: count })));
    assertNoHint();
  }
});

const ineligible = [
  { label: 'worker unavailable', evidence: supplied({ worker: false }), noDatasets: false, allowed: false },
  { label: 'first dataset without export', evidence: supplied({ actions: new Map<string, string[]>([
    ['demo.alpha', ['discover', 'query']], ['demo.beta', ['discover', 'query', 'export']],
  ]) }), noDatasets: false, allowed: false },
  { label: 'second dataset without export', evidence: supplied({ actions: new Map<string, string[]>([
    ['demo.alpha', ['discover', 'query', 'export']], ['demo.beta', ['discover', 'query']],
  ]) }), noDatasets: false, allowed: false },
  { label: 'second dataset not returned', evidence: supplied({ actions: new Map<string, string[]>([
    ['demo.alpha', ['discover', 'query', 'export']],
  ]) }), noDatasets: false, allowed: false },
  { label: 'no applied datasets', evidence: supplied(), noDatasets: true, allowed: false },
  { label: 'permission list busy', evidence: supplied({ busy: true }), noDatasets: false, allowed: true },
  { label: 'permission list failed', evidence: supplied({ error: new Error('Synthetic permission list unavailable') }), noDatasets: false, allowed: true },
];

it.each(ineligible)('does not recommend export when the supplied state is $label', ({ evidence, noDatasets, allowed }) => {
  function result(count: number): QueryResponse {
    const returned = fixture(count);
    return noDatasets ? { ...returned, applied: { ...returned.applied, datasets: [] } } : returned;
  }
  const first = result(2);
  expect(exportAllowed(first, evidence.actions, evidence.worker)).toBe(allowed);
  const view = render(presentation(first, evidence));
  expect(screen.getByText(message('rows', first.row_count))).toBeTruthy();
  assertNoHint();
  const large = result(201);
  view.rerender(presentation(large, evidence));
  expect(screen.getByText(message('rows', large.row_count))).toBeTruthy();
  assertNoHint();
});

it('removes an existing recommendation as the supplied eligibility becomes incomplete and restores only the current cap', () => {
  const result = fixture();
  const view = render(presentation(result));
  assertKnown(result, 'rows', 12_345);
  for (const state of [
    supplied({ busy: true }),
    supplied({ error: new Error('Synthetic list unavailable') }),
    supplied({ worker: false }),
    supplied({ actions: new Map<string, string[]>([['demo.alpha', ['discover', 'query', 'export']]]) }),
    supplied({ maxRows: undefined }),
  ]) {
    view.rerender(presentation(result, state));
    assertNoHint();
    expect(screen.getByText(message('rows', result.row_count))).toBeTruthy();
  }
  view.rerender(presentation(result, supplied({ maxRows: 29 })));
  assertKnown(result, 'rows', 29);
  expect(screen.queryByText(hint(12_345))).toBeNull();
});

it('does not retain advice from a previous result when returned datasets or truncation reason change', () => {
  const oldResult = fixture();
  const view = render(presentation(oldResult));
  assertKnown(oldResult, 'rows', 12_345);
  const next = fixture(201);
  next.query_id = NEXT_QUERY_ID;
  next.applied = { ...next.applied, datasets: [
    { name: 'demo.gamma', row_filtered: false, masked_columns: ['contact'] },
  ] };
  view.rerender(presentation(next));
  assertNoHint();
  expect(screen.getByText('查询编号：' + NEXT_QUERY_ID)).toBeTruthy();
  expect(screen.queryByText('查询编号：' + QUERY_ID)).toBeNull();
  const current = supplied({ actions: new Map<string, string[]>([['demo.gamma', ['discover', 'query', 'export']]]), maxRows: 87 });
  view.rerender(presentation(next, current));
  assertKnown(next, 'rows', 87);
  const unknown = Object.assign({ ...next }, { truncated_by: null });
  view.rerender(presentation(unknown, current));
  expect(screen.getByText('结果已截断，仅显示前 201 行。')).toBeTruthy();
  assertNoHint();
  const bytes = { ...next, truncated_by: 'bytes' as const };
  view.rerender(presentation(bytes, current));
  assertKnown(bytes, 'bytes', 87);
  expect(screen.queryByText(message('rows', 201))).toBeNull();
});

it('accepts a known zero returned count without inventing an export size or adding an action', () => {
  const result = { ...fixture(0), truncated_by: 'bytes' as const };
  render(presentation(result, supplied({ maxRows: 9 })));
  assertKnown(result, 'bytes', 9);
  expect(screen.getByText('仅显示 0 行 · 17 ms')).toBeTruthy();
  expect(screen.queryByRole('button', { name: /导出/ })).toBeNull();
});
