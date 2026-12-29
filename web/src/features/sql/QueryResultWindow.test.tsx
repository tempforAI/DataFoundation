import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Space } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { renderQueryResultPanel } from './QueryResultPanel';
import type { QueryResponse } from './model';

const QUERY_ID = '00000000-0000-4000-8000-000000000701';
const NEXT_QUERY_ID = '00000000-0000-4000-8000-000000000702';
const REGION_NAME = '查询结果滚动区';
const TABLE_NAME = '查询结果';
const COPY_NAME = '复制可见行 CSV';
const HEADER_HEIGHT = 40;
const MIN_ROW_HEIGHT = 40;
const EXTRA_TEXT_LINE = 24;
const timezone = 'Asia/Shanghai';
const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
const writeText = vi.fn<(text: string) => Promise<void>>();
const network = vi.fn<() => Promise<never>>();

type Geometry = {
  width: number;
  height: number;
  border: number;
  missingRow: HTMLTableRowElement | null;
  zeroRows: boolean;
  zeroBody: boolean;
};
let geometry: Geometry;

function rect(top: number, height: number, width: number): DOMRect {
  return new DOMRect(20, top, width, height);
}

function portOf(element: Element): HTMLElement | null {
  const port = element.closest('[role="region"][aria-label="' + REGION_NAME + '"]');
  return port instanceof HTMLElement ? port : null;
}

function tableOf(port: HTMLElement): HTMLTableElement | null {
  return port.querySelector<HTMLTableElement>('table[aria-label="' + TABLE_NAME + '"]');
}

function rowsOf(table: HTMLTableElement): HTMLTableRowElement[] {
  return Array.from(table.tBodies[0]?.rows ?? []);
}

// This substitutes jsdom's missing layout only. A row's position comes from the
// current DOM order and actual spacer CSS, never from a requested result index.
function renderedTableWidth(table: HTMLTableElement | null): number {
  const minimum = Number.parseFloat(table?.style.minWidth ?? '');
  return Math.max(geometry.width, Number.isFinite(minimum) ? minimum : 0);
}

function naturalHeight(row: HTMLTableRowElement): number {
  if (row.getAttribute('aria-hidden') === 'true') {
    const height = row.style.height || row.cells[0]?.style.height || '0';
    return Math.max(0, Number.parseFloat(height) || 0);
  }
  const width = renderedTableWidth(row.closest('table'));
  const capacity = Math.max(8, Math.floor((width / Math.max(1, row.cells.length) - 16) / 8));
  const lines = Math.max(1, ...Array.from(row.cells, cell =>
    (cell.textContent ?? '').split('\n').reduce((sum, line) =>
      sum + Math.max(1, Math.ceil(line.length / capacity)), 0)));
  return MIN_ROW_HEIGHT + (lines - 1) * EXTRA_TEXT_LINE;
}

function tableHeight(table: HTMLTableElement): number {
  return (table.tHead?.rows.length ?? 0) * HEADER_HEIGHT +
    rowsOf(table).reduce((sum, row) => sum + naturalHeight(row), 0);
}

function measuredRect(element: Element): DOMRect | null {
  const port = portOf(element);
  if (!port) return null;
  if (element === port) return rect(100, geometry.height + 2 * geometry.border, geometry.width + 2 * geometry.border);
  const table = tableOf(port);
  if (!table) return null;
  const top = 100 + geometry.border - port.scrollTop;
  const width = renderedTableWidth(table);
  if (element === table) return rect(top, tableHeight(table), width);
  if (element === table.tBodies[0]) {
    if (geometry.zeroBody) return rect(0, 0, 0);
    const head = (table.tHead?.rows.length ?? 0) * HEADER_HEIGHT;
    return rect(top + head, tableHeight(table) - head, width);
  }
  if (element === table.tHead || element.parentElement === table.tHead) {
    return rect(top, (table.tHead?.rows.length ?? 0) * HEADER_HEIGHT, width);
  }
  const row = element.closest('tr');
  if (row instanceof HTMLTableRowElement && row.closest('table') === table) {
    let offset = (table.tHead?.rows.length ?? 0) * HEADER_HEIGHT;
    for (const sibling of rowsOf(table)) {
      const height = naturalHeight(sibling);
      if (sibling === row) {
        if (row.hasAttribute('data-result-index') && (geometry.zeroRows || geometry.missingRow === row)) {
          return rect(0, 0, 0);
        }
        return rect(top + offset, height, width);
      }
      offset += height;
    }
  }
  return null;
}

class GeometryObserver implements ResizeObserver {
  static observers = new Set<GeometryObserver>();
  readonly targets = new Set<Element>();

  constructor(private readonly callback: ResizeObserverCallback) {
    GeometryObserver.observers.add(this);
  }

  observe(target: Element): void { this.targets.add(target); }
  unobserve(target: Element): void { this.targets.delete(target); }
  disconnect(): void {
    this.targets.clear();
    GeometryObserver.observers.delete(this);
  }

  static deliver(): void {
    for (const observer of Array.from(GeometryObserver.observers)) {
      const entries: ResizeObserverEntry[] = Array.from(observer.targets)
        .filter(target => target.isConnected)
        .map(target => {
          const bounds = target.getBoundingClientRect();
          const size = { inlineSize: bounds.width, blockSize: bounds.height };
          return {
            target,
            contentRect: new DOMRectReadOnly(0, 0, bounds.width, bounds.height),
            borderBoxSize: [size], contentBoxSize: [size], devicePixelContentBoxSize: [size],
          };
        });
      if (entries.length > 0) observer.callback(entries, observer);
    }
  }
}

function name(index: number, prefix = '合成行'): string {
  return prefix + '-' + String(index).padStart(5, '0');
}

function fixture(total = 10_000, prefix = '合成行', overrides: Partial<QueryResponse> = {}): QueryResponse {
  return {
    query_id: QUERY_ID,
    columns: [{ name: '行标识', type: 'VARCHAR', masked: false }],
    rows: Array.from({ length: total }, (_, index) => [name(index + 1, prefix)]),
    row_count: total,
    elapsed_ms: 17,
    truncated: false,
    truncated_by: null,
    applied: {
      summary: '已返回投影：普通合成数据。',
      filtered: false,
      datasets: [{ name: 'demo.synthetic_window', row_filtered: false, masked_columns: [] }],
    },
    ...overrides,
  };
}

function Panel({ result }: { result: QueryResponse }): ReactElement {
  const [page, setPage] = useState(1);
  const [notice, setNotice] = useState('');
  return <>
    <Space direction="vertical" style={{ width: '100%' }}>
      {renderQueryResultPanel({ result, timezone, page, onPageChange: setPage, onNotice: setNotice })}
    </Space>
    <output aria-label="本地提示">{notice}</output>
  </>;
}

function port(): HTMLElement {
  return screen.getByRole('region', { name: REGION_NAME });
}

function table(): HTMLTableElement {
  const result = screen.getByRole('table', { name: TABLE_NAME });
  if (!(result instanceof HTMLTableElement)) throw new Error('Expected a native result table');
  return result;
}

function dataRows(): HTMLTableRowElement[] {
  return Array.from(table().querySelectorAll<HTMLTableRowElement>('tbody > tr[data-result-index]'));
}

function rowIndex(row: HTMLTableRowElement): number {
  const index = Number(row.dataset.resultIndex);
  expect(Number.isInteger(index)).toBe(true);
  expect(index).toBeGreaterThanOrEqual(0);
  return index;
}

function visibleRows(): HTMLTableRowElement[] {
  const viewport = port();
  const bounds = viewport.getBoundingClientRect();
  let top = bounds.top + viewport.clientTop;
  const bottom = top + viewport.clientHeight;
  const heading = table().tHead?.getBoundingClientRect();
  if (heading && heading.bottom > top && heading.top < bottom) {
    top = Math.min(bottom, Math.max(top, heading.bottom));
  }
  if (bounds.width <= 0 || viewport.clientHeight <= 0 || bottom <= top) return [];
  return dataRows().filter(row => {
    const measured = row.getBoundingClientRect();
    return measured.width > 0 && measured.height > 0 && measured.bottom > top && measured.top < bottom;
  });
}

function visibleIndices(): number[] {
  return visibleRows().map(rowIndex);
}

function csv(result: QueryResponse, indices: number[]): string {
  const quote = (value: unknown): string => {
    const original = value === null || value === undefined ? '' :
      value === '' ? '(空字符串)' : typeof value === 'object' ? (JSON.stringify(value) ?? '—') : String(value);
    const safe = typeof value === 'string' && /^[\s]*[=+\-@]/.test(original) ? "'" + original : original;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  return [result.columns.map(column => quote(column.name)).join(','),
    ...indices.map(index => result.columns.map((_column, column) => quote(result.rows[index]?.[column])).join(','))]
    .join('\r\n');
}

async function settle(): Promise<void> {
  for (let round = 0; round < 6; round += 1) {
    await act(async () => {
      GeometryObserver.deliver();
      await new Promise<void>(resolve => { window.setTimeout(resolve, 0); });
    });
  }
}

async function scroll(top: number): Promise<void> {
  const viewport = port();
  await act(async () => {
    viewport.scrollTop = Math.max(0, Math.min(top, Math.max(0, viewport.scrollHeight - viewport.clientHeight)));
    fireEvent.scroll(viewport);
  });
  await settle();
}

async function bottom(): Promise<void> {
  for (let round = 0; round < 3; round += 1) {
    const viewport = port();
    await scroll(viewport.scrollHeight - viewport.clientHeight);
  }
}

function assertWindow(result: QueryResponse): {
  firstVisible: number; lastVisible: number; domRows: number;
  mountedRows: number; mountedFirst: number; mountedLast: number;
} {
  const resultTable = table();
  const allRows = new Set(resultTable.querySelectorAll('tr,[role="row"],[data-result-index],[data-row-key]'));
  const mounted = dataRows();
  const visible = visibleIndices();
  expect(allRows.size).toBeLessThanOrEqual(200);
  expect(mounted.length).toBeGreaterThan(0);
  expect(mounted.length).toBeLessThanOrEqual(190);
  expect(visible.length).toBeGreaterThan(0);
  expect(resultTable.getAttribute('aria-rowcount')).toBe(String(result.rows.length + 1));
  expect(resultTable.tHead?.rows[0]?.getAttribute('aria-rowindex')).toBe('1');
  mounted.forEach(row => {
    const index = rowIndex(row);
    expect(row.getAttribute('aria-rowindex')).toBe(String(index + 2));
    expect(row.hidden).toBe(false);
    expect(getComputedStyle(row).display).not.toBe('none');
    expect(getComputedStyle(row).visibility).not.toBe('hidden');
    expect(row.cells[0]?.textContent).toBe(String(result.rows[index]?.[0]));
  });
  visible.slice(1).forEach((index, offset) => expect(index).toBe((visible[offset] ?? -2) + 1));
  const firstVisible = visible[0];
  const lastVisible = visible.at(-1);
  const firstMounted = mounted[0];
  const lastMounted = mounted.at(-1);
  if (firstVisible === undefined || lastVisible === undefined || !firstMounted || !lastMounted) {
    throw new Error('Expected measured, contiguous returned rows');
  }
  return {
    firstVisible: firstVisible + 1, lastVisible: lastVisible + 1, domRows: allRows.size,
    mountedRows: mounted.length, mountedFirst: rowIndex(firstMounted) + 1, mountedLast: rowIndex(lastMounted) + 1,
  };
}

async function copyExpected(result: QueryResponse, expected: number[]): Promise<void> {
  expect(visibleIndices()).toEqual(expected);
  const count = writeText.mock.calls.length;
  fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
  await waitFor(() => expect(writeText).toHaveBeenCalledTimes(count + 1));
  expect(writeText).toHaveBeenLastCalledWith(csv(result, expected));
}

beforeEach(() => {
  geometry = { width: 900, height: 420, border: 0, missingRow: null, zeroRows: false, zeroBody: false };
  writeText.mockReset().mockResolvedValue(undefined);
  network.mockReset().mockImplementation(async () => { throw new Error('The display must not request data'); });
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  vi.stubGlobal('fetch', network);
  vi.stubGlobal('ResizeObserver', GeometryObserver);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) =>
    window.setTimeout(() => callback(performance.now()), 0));
  vi.stubGlobal('cancelAnimationFrame', (handle: number) => { window.clearTimeout(handle); });

  const originalRect = Element.prototype.getBoundingClientRect;
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    return measuredRect(this) ?? originalRect.call(this);
  });
  const originalClientHeight = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight')?.get;
  vi.spyOn(Element.prototype, 'clientHeight', 'get').mockImplementation(function (this: Element) {
    return this === portOf(this) ? geometry.height : Number(originalClientHeight?.call(this) ?? 0);
  });
  const originalClientWidth = Object.getOwnPropertyDescriptor(Element.prototype, 'clientWidth')?.get;
  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockImplementation(function (this: Element) {
    return this === portOf(this) ? geometry.width : Number(originalClientWidth?.call(this) ?? 0);
  });
  const originalClientTop = Object.getOwnPropertyDescriptor(Element.prototype, 'clientTop')?.get;
  vi.spyOn(Element.prototype, 'clientTop', 'get').mockImplementation(function (this: Element) {
    return this === portOf(this) ? geometry.border : Number(originalClientTop?.call(this) ?? 0);
  });
  const originalScrollHeight = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollHeight')?.get;
  vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(function (this: Element) {
    const viewport = portOf(this);
    const resultTable = viewport && tableOf(viewport);
    return this === viewport && resultTable ? tableHeight(resultTable) :
      Number(originalScrollHeight?.call(this) ?? 0);
  });
  const originalOffsetHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetHeight')?.get;
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
    return measuredRect(this)?.height ?? Number(originalOffsetHeight?.call(this) ?? 0);
  });
});

afterEach(() => {
  try { expect(network).not.toHaveBeenCalled(); }
  finally {
    cleanup();
    GeometryObserver.observers.clear();
    vi.restoreAllMocks();
    if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor);
    else Reflect.deleteProperty(navigator, 'clipboard');
    vi.unstubAllGlobals();
  }
});

it('scrolls 10000 already-returned rows from first through middle and last and back with bounded real DOM', async () => {
  const result = fixture();
  render(<Panel result={result} />);
  const originalRows = Array.from(document.querySelectorAll<HTMLTableRowElement>(
    'tbody > tr[data-row-key],tbody > tr[data-result-index]'));
  const originalNumbers = originalRows.map(row =>
    Number(/合成行-(\d+)/.exec(row.cells[0]?.textContent ?? '')?.[1] ?? 0));
  expect(screen.queryByRole('region', { name: REGION_NAME }),
    JSON.stringify({ mounted: originalRows.length, first: originalNumbers[0] ?? 0,
      last: originalNumbers.at(-1) ?? 0, pagination: Number(screen.queryByTitle('2') !== null) }))
    .not.toBeNull();
  await settle();
  expect(screen.queryByTitle('2')).toBeNull();
  expect(screen.queryByRole('button', { name: '复制当前页 CSV' })).toBeNull();
  const stations: Array<ReturnType<typeof assertWindow> & { station: number }> = [];
  stations.push({ station: 0, ...assertWindow(result) });
  expect(stations[0]?.firstVisible).toBe(1);
  expect(screen.queryByText(name(10_000))).toBeNull();
  const middle = port().scrollHeight / 2;
  await scroll(middle);
  stations.push({ station: 1, ...assertWindow(result) });
  expect(stations[1]?.firstVisible).toBeGreaterThan(3000);
  expect(stations[1]?.lastVisible).toBeLessThan(7000);
  expect(screen.queryByText(name(1))).toBeNull();
  await bottom();
  stations.push({ station: 2, ...assertWindow(result) });
  expect(stations[2]?.lastVisible).toBe(10_000);
  expect(screen.getByText(name(10_000))).toBeTruthy();
  expect(screen.queryByText(name(1))).toBeNull();
  await scroll(middle);
  stations.push({ station: 3, ...assertWindow(result) });
  expect(stations[3]?.firstVisible).toBeGreaterThan(3000);
  expect(stations[3]?.lastVisible).toBeLessThan(7000);
  expect(screen.queryByText(name(10_000))).toBeNull();
  await scroll(0);
  stations.push({ station: 4, ...assertWindow(result) });
  expect(stations[4]?.firstVisible).toBe(1);
  expect(screen.getByText(name(1))).toBeTruthy();
  expect(screen.queryByText(name(10_000))).toBeNull();
  expect(writeText).not.toHaveBeenCalled();
  expect(network).not.toHaveBeenCalled();
  console.info('C37_RESULT_WINDOW ' + JSON.stringify({ total: result.rows.length, stations }));
});

it('keeps exactly 200 returned rows on the original 20-row local pages', async () => {
  render(<Panel result={fixture(200)} />);
  expect(screen.queryByRole('region', { name: REGION_NAME })).toBeNull();
  expect(screen.queryByRole('button', { name: COPY_NAME })).toBeNull();
  const first = screen.getByRole('table');
  expect(first.querySelectorAll('tbody > tr[data-row-key]')).toHaveLength(20);
  expect(screen.getByText(name(1))).toBeTruthy();
  expect(screen.queryByText(name(21))).toBeNull();
  fireEvent.click(screen.getByTitle('10'));
  await waitFor(() => expect(screen.getByText(name(200))).toBeTruthy());
  expect(screen.queryByText(name(1))).toBeNull();
  expect(first.querySelectorAll('tbody > tr[data-row-key]')).toHaveLength(20);
  expect(screen.getByRole('button', { name: '复制当前页 CSV' })).toBeTruthy();
});

it('uses continuous scrolling at 201 rows rather than another local page', async () => {
  const result = fixture(201);
  render(<Panel result={result} />);
  await settle();
  expect(screen.queryByTitle('2')).toBeNull();
  expect(assertWindow(result).firstVisible).toBe(1);
  await bottom();
  expect(assertWindow(result).lastVisible).toBe(201);
  expect(screen.getByText(name(201))).toBeTruthy();
  expect(screen.queryByText(name(1))).toBeNull();
});

it('keeps a named focusable native table with absolute accessible row positions after scrolling', async () => {
  const result = fixture(1000);
  render(<Panel result={result} />);
  await settle();
  const viewport = port();
  expect(viewport.tabIndex).toBe(0);
  viewport.focus();
  expect(document.activeElement).toBe(viewport);
  expect(table().tagName).toBe('TABLE');
  expect(within(table()).getAllByRole('columnheader')).toHaveLength(1);
  expect(within(table()).getByRole('columnheader').textContent).toContain('行标识');
  await scroll(viewport.scrollHeight / 2);
  assertWindow(result);
  expect(dataRows().some(row => rowIndex(row) > 200)).toBe(true);
  const hidden = Array.from(table().querySelectorAll('tr[data-result-spacer]'));
  hidden.forEach(row => expect(row.getAttribute('aria-hidden')).toBe('true'));
});

it('copies only uniform rows intersecting the real viewport, including partial but not buffered rows', async () => {
  geometry.height = 240;
  const result = fixture(201);
  render(<Panel result={result} />);
  await settle();
  await copyExpected(result, [0, 1, 2, 3, 4]);
  expect(dataRows().some(row => rowIndex(row) > 4)).toBe(true);
  await scroll(50);
  await copyExpected(result, [0, 1, 2, 3, 4, 5, 6]);
  expect(writeText.mock.calls.at(-1)?.[0]).not.toContain(name(8));
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
    .toBe('已复制当前可见行的 CSV 文本（公式前缀已安全处理）。'));
});

const THREE_LINES = '甲\n乙\n丙';
const ELEVEN_LINES = Array.from({ length: 11 }, (_, index) => '长段落' + String(index + 1)).join('\n');

function uneven(): QueryResponse {
  return fixture(201, '合成行', {
    columns: [{ name: '行标识', type: 'VARCHAR', masked: false },
      { name: '说明', type: 'VARCHAR', masked: false }],
    rows: Array.from({ length: 201 }, (_, index) =>
      [name(index + 1), index === 1 ? THREE_LINES : index === 2 ? ELEVEN_LINES : '短']),
  });
}

it.each([
  { top: 80, indices: [1, 2], label: 'touching first bottom excluded' },
  { top: 168, indices: [2], label: 'both exact boundaries excluded' },
  { top: 169, indices: [2, 3], label: 'a partial following row included' },
])('uses independently calculated nonuniform geometry: $label', async ({ top, indices }) => {
  geometry.height = 280;
  const result = uneven();
  render(<Panel result={result} />);
  await settle();
  await scroll(top);
  // Independent hand calculation: header40, row1=40, row2=88, row3=280.
  // Their cumulative edges are 40,80,168,448,488; this viewport is 280px.
  expect(visibleIndices()).toEqual(indices);
  expect(dataRows().some(row => rowIndex(row) === 0)).toBe(true);
  expect(dataRows().some(row => rowIndex(row) === 3)).toBe(true);
  const count = writeText.mock.calls.length;
  fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
  await waitFor(() => expect(writeText).toHaveBeenCalledTimes(count + 1));
  const header = '"行标识","说明"';
  const literal = top === 80 ? header + '\r\n"合成行-00002","甲\n乙\n丙"\r\n"合成行-00003","' + ELEVEN_LINES + '"' :
    top === 168 ? header + '\r\n"合成行-00003","' + ELEVEN_LINES + '"' :
      header + '\r\n"合成行-00003","' + ELEVEN_LINES + '"\r\n"合成行-00004","短"';
  expect(writeText).toHaveBeenLastCalledWith(literal);
  assertWindow(result);
});

it('preserves a long multiline value taller than the viewport without truncating it or copying neighbors', async () => {
  geometry.height = 120;
  const result = uneven();
  render(<Panel result={result} />);
  await settle();
  await scroll(170);
  await copyExpected(result, [2]);
  const row = visibleRows()[0];
  expect(row?.cells[1]?.textContent).toBe(ELEVEN_LINES);
  expect(row?.getBoundingClientRect().height).toBe(280);
  const cell = row?.cells[1];
  if (!cell) throw new Error('Expected a returned multiline cell');
  expect(getComputedStyle(cell).whiteSpace).toBe('pre-wrap');
  expect(getComputedStyle(cell).textOverflow).not.toBe('ellipsis');
  expect(getComputedStyle(cell).overflow).not.toBe('hidden');
  expect(writeText.mock.calls.at(-1)?.[0]).not.toContain(name(2));
  expect(writeText.mock.calls.at(-1)?.[0]).not.toContain(name(4));
});

it('remeasures a resized viewport and copies only its newly intersecting returned rows', async () => {
  geometry.height = 240;
  const result = fixture(1000);
  render(<Panel result={result} />);
  await settle();
  await copyExpected(result, [0, 1, 2, 3, 4]);
  geometry.height = 120;
  geometry.width = 600;
  await settle();
  expect(port().clientHeight).toBe(120);
  await copyExpected(result, [0, 1]);
  assertWindow(result);
});

it('remeasures natural multiline wrapping after a width change without truncating returned text', async () => {
  geometry.height = 240;
  const longText = '宽度变化段落'.repeat(13);
  const result = fixture(201, '合成行', {
    columns: [{ name: '行标识', type: 'VARCHAR', masked: false },
      { name: '说明', type: 'VARCHAR', masked: false }],
    rows: Array.from({ length: 201 }, (_, index) => [name(index + 1), index === 0 ? longText : '短']),
  });
  render(<Panel result={result} />);
  await settle();
  expect(dataRows()[0]?.getBoundingClientRect().height).toBe(64);
  await copyExpected(result, [0, 1, 2, 3, 4]);
  geometry.width = 300;
  await settle();
  expect(dataRows()[0]?.getBoundingClientRect().height).toBe(136);
  expect(dataRows()[0]?.cells[1]?.textContent).toBe(longText);
  await copyExpected(result, [0, 1, 2]);
  assertWindow(result);
});

it('invalidates an offscreen narrow-row height before using the new wide-layout scroll position', async () => {
  geometry.height = 240;
  geometry.width = 300;
  const longText = '宽度'.repeat(24);
  const result = fixture(10_000, '合成行', {
    columns: [{ name: '行标识', type: 'VARCHAR', masked: false },
      { name: '说明', type: 'VARCHAR', masked: false }],
    rows: Array.from({ length: 10_000 }, (_, index) => [name(index + 1), index === 0 ? longText : '短']),
  });
  render(<Panel result={result} />);
  await settle();
  expect(dataRows()[0]?.getBoundingClientRect().height).toBe(88);
  await scroll(8000);
  expect(dataRows().some(row => rowIndex(row) === 0)).toBe(false);
  geometry.width = 900;
  await settle();
  expect(dataRows().some(row => rowIndex(row) === 0)).toBe(false);
  await scroll(4040);
  // In this independent wide layout all 10000 rows are exactly 40px:
  // header40 + 100 preceding rows * 40 = row101 starts at scrollTop4040.
  // Retaining the now-unmounted row1's old 88px height would shift this window.
  await copyExpected(result, [100, 101, 102, 103, 104, 105]);
  expect(visibleRows()[0]?.cells[0]?.textContent).toBe('合成行-00101');
  assertWindow(result);
});

it.each(['height', 'width', 'rows', 'body'] as const)(
  'does not write copied data while current %s geometry is unavailable', async missing => {
    const result = fixture(201);
    render(<Panel result={result} />);
    await settle();
    if (missing === 'height') geometry.height = 0;
    else if (missing === 'width') geometry.width = 0;
    else if (missing === 'rows') geometry.zeroRows = true;
    else geometry.zeroBody = true;
    fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
    await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
      .toBe('当前可见行尚未稳定，请稍后再试。'));
    expect(writeText).not.toHaveBeenCalled();
    geometry.height = 420;
    geometry.width = 900;
    geometry.zeroRows = false;
    geometry.zeroBody = false;
    await settle();
    const visible = visibleIndices();
    await copyExpected(result, visible);
  },
);

it('does not infer complete coverage when one actually intersecting row has no measured rectangle', async () => {
  geometry.height = 240;
  render(<Panel result={fixture(201)} />);
  await settle();
  const missing = visibleRows()[1];
  if (!missing) throw new Error('Expected an intersecting returned row');
  geometry.missingRow = missing;
  fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
    .toBe('当前可见行尚未稳定，请稍后再试。'));
  expect(writeText).not.toHaveBeenCalled();
});

it.each([
  { label: 'a different query identifier', query_id: NEXT_QUERY_ID },
  { label: 'new returned rows with the same identifier', query_id: QUERY_ID },
])('never copies previous returned rows after $label replaces the projection', async ({ query_id }) => {
  geometry.height = 240;
  const oldResult = fixture(1000, '旧返回');
  const currentResult = fixture(1000, '新返回', { query_id });
  const view = render(<Panel result={oldResult} />);
  await settle();
  await scroll(port().scrollHeight / 2);
  const oldVisible = visibleIndices();
  await copyExpected(oldResult, oldVisible);
  writeText.mockClear();
  view.rerender(<Panel result={currentResult} />);
  // A new layout that is not observable must not copy the previous projection.
  geometry.zeroRows = true;
  fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
    .toBe('当前可见行尚未稳定，请稍后再试。'));
  expect(writeText).not.toHaveBeenCalled();
  geometry.zeroRows = false;
  await settle();
  expect(port().scrollTop).toBe(0);
  expect(visibleIndices()[0]).toBe(0);
  expect(screen.queryByText(name(1, '旧返回'))).toBeNull();
  expect(table().textContent).not.toContain('旧返回');
  assertWindow(currentResult);
  const currentVisible = visibleIndices();
  await copyExpected(currentResult, currentVisible);
  expect(writeText.mock.calls.every(call => !call[0]?.includes('旧返回'))).toBe(true);
  expect(screen.getByText('查询编号：' + query_id)).toBeTruthy();
});

it('removes the large scroll window when a newly returned small projection replaces it', async () => {
  const view = render(<Panel result={fixture(1000)} />);
  await settle();
  await bottom();
  const small = fixture(3, '新小结果', { query_id: NEXT_QUERY_ID });
  view.rerender(<Panel result={small} />);
  expect(screen.queryByRole('region', { name: REGION_NAME })).toBeNull();
  expect(screen.queryByRole('button', { name: COPY_NAME })).toBeNull();
  expect(screen.queryByText(name(1000))).toBeNull();
  expect(screen.getByText(name(1, '新小结果'))).toBeTruthy();
  expect(screen.getByText(name(3, '新小结果'))).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: '复制当前页 CSV' }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(
    '"行标识"\r\n"新小结果-00001"\r\n"新小结果-00002"\r\n"新小结果-00003"'));
});

it('preserves only the returned displayed columns, masked text and original CSV/value formatting', async () => {
  geometry.width = 4000;
  geometry.height = 104;
  const memo = '逗号,引号"与换行\n下一段';
  const first = ['原返回-00001', '138****1111', null, '', 12345, '12345678901234.012345',
    '2026-12-24T18:00:00+00:00', '2026-12-24T18:00:00.123456', '2026-12-24', memo, '=1+1'];
  const result = fixture(201, '合成行', {
    columns: [
      { name: 'id', type: 'VARCHAR', masked: false },
      { name: 'contact', type: 'VARCHAR', masked: true },
      { name: 'nullable', type: 'VARCHAR', masked: false },
      { name: 'empty', type: 'VARCHAR', masked: false },
      { name: 'integer', type: 'INTEGER', masked: false },
      { name: 'amount', type: 'DECIMAL(20,6)', masked: false },
      { name: 'instant', type: 'TIMESTAMP WITH TIME ZONE', masked: false },
      { name: 'local', type: 'TIMESTAMP', masked: false },
      { name: 'day', type: 'DATE', masked: false },
      { name: 'memo', type: 'VARCHAR', masked: false },
      { name: 'literal', type: 'VARCHAR', masked: false },
    ],
    rows: Array.from({ length: 201 }, (_, index) => index === 0 ? first : [name(index + 1),
      '139****2222', null, '', 1, '1.000000', '2026-12-24T18:00:00+00:00',
      '2026-12-24T18:00:00', '2026-12-24', '短', '普通']),
    applied: { summary: '已返回投影：contact 已脱敏。', filtered: false,
      datasets: [{ name: 'demo.synthetic_window', row_filtered: false, masked_columns: ['contact'] }] },
  });
  render(<Panel result={result} />);
  await settle();
  expect(visibleIndices()).toEqual([0]);
  const shown = visibleRows()[0];
  if (!shown) throw new Error('Expected a returned projected row');
  expect(shown.cells).toHaveLength(result.columns.length);
  const headers = within(table()).getAllByRole('columnheader');
  expect(headers).toHaveLength(result.columns.length);
  headers.forEach((header, index) => expect(header.textContent).toContain(result.columns[index]?.name));
  expect(Array.from(shown.cells, cell => cell.textContent)).toEqual([
    '原返回-00001', '138****1111', '(空)', '(空字符串)', '12,345', '12345678901234.012345',
    '2026-12-25 02:00:00', '2026-12-24T18:00:00.123456', '2026-12-24', memo, '=1+1',
  ]);
  expect(within(shown).getByTitle('已按你的权限脱敏').textContent).toBe('138****1111');
  expect(shown.textContent).toContain('(空)');
  expect(shown.textContent).toContain('(空字符串)');
  expect(shown.textContent).toContain('12,345');
  expect(shown.textContent).toContain('12345678901234.012345');
  expect(shown.textContent).toContain('2026-12-25 02:00:00');
  expect(shown.textContent).toContain('2026-12-24T18:00:00.123456');
  expect(shown.textContent).toContain(memo);
  expect(within(shown).getByText('=1+1')).toBeTruthy();
  expect(within(shown).queryByText("'=1+1")).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
  await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
  expect(writeText).toHaveBeenCalledWith(
    '"id","contact","nullable","empty","integer","amount","instant","local","day","memo","literal"\r\n' +
    '"原返回-00001","138****1111","","(空字符串)","12345","12345678901234.012345","2026-12-24T18:00:00+00:00","2026-12-24T18:00:00.123456","2026-12-24","逗号,引号""与换行\n下一段","\'=1+1"',
  );
});

it('uses the actual client viewport rather than counting the scrollport border as visible data', async () => {
  geometry.height = 240;
  geometry.border = 3;
  const result = fixture(201);
  render(<Panel result={result} />);
  await settle();
  expect(port().clientTop).toBe(3);
  expect(port().getBoundingClientRect().height).toBe(246);
  expect(port().clientHeight).toBe(240);
  await copyExpected(result, [0, 1, 2, 3, 4]);
  await scroll(50);
  await copyExpected(result, [0, 1, 2, 3, 4, 5, 6]);
});

it('retains an explicit clipboard-unavailable notice for the measured visible rows', async () => {
  render(<Panel result={fixture(201)} />);
  await settle();
  writeText.mockRejectedValueOnce(new Error('Synthetic clipboard unavailable'));
  fireEvent.click(screen.getByRole('button', { name: COPY_NAME }));
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
    .toBe('剪贴板不可用，请手动选择当前可见行文本。'));
  expect(writeText).toHaveBeenCalledTimes(1);
});

it.each([
  { truncated_by: 'rows' as const, message: '结果超限，仅显示前 201 行。' },
  { truncated_by: 'bytes' as const, message: '结果体积超限，仅显示前 201 行。' },
])('preserves the original $truncated_by notice and returned count for the large window', async ({ truncated_by, message }) => {
  const result = fixture(201, '合成行', { truncated: true, truncated_by });
  render(<Panel result={result} />);
  await settle();
  expect(screen.getByText(message)).toBeTruthy();
  expect(screen.getByText('仅显示 201 行 · 17 ms')).toBeTruthy();
  expect(screen.getByText(result.applied.summary)).toBeTruthy();
  expect(screen.getByText('查询编号：' + QUERY_ID)).toBeTruthy();
  expect(screen.queryByTitle('2')).toBeNull();
  assertWindow(result);
  expect(writeText).not.toHaveBeenCalled();
});

it('keeps the original supplied query identifier and its copy notice for large returned results', async () => {
  render(<Panel result={fixture(201)} />);
  await settle();
  expect(screen.getByText('查询编号：' + QUERY_ID)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: '复制查询编号' }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(QUERY_ID));
  expect(screen.getByLabelText('本地提示').textContent).toBe('已复制查询编号。');
});
