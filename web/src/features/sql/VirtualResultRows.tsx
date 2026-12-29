import { Button, Space } from 'antd';
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { visiblePageCsv } from './model';
import { ResultColumnHeading, ResultValue } from './ResultValue';
import type { QueryResponse } from './model';

type Props = { result: QueryResponse; timezone: string; onNotice: (message: string) => void };
type Range = { start: number; end: number };
type MeasuredRow = { index: number; top: number; bottom: number };
const ESTIMATED_HEIGHT = 40;
const OVERSCAN = 4;
const MAX_MOUNTED_ROWS = 190;
const EPSILON = 0.5;

function offsetsFor(count: number, heights: ReadonlyMap<number, number>): number[] {
  const offsets = [0];
  for (let index = 0; index < count; index += 1) {
    offsets.push((offsets[index] ?? 0) + (heights.get(index) ?? ESTIMATED_HEIGHT));
  }
  return offsets;
}

function rowAt(offsets: readonly number[], offset: number): number {
  let low = 0;
  let high = Math.max(0, offsets.length - 2);
  while (low < high) {
    const middle = Math.floor((low + high) / 2);
    if ((offsets[middle + 1] ?? 0) <= offset) low = middle + 1;
    else high = middle;
  }
  return low;
}

// Reset measurement and scroll state even if a new returned projection reuses its query ID.
export function VirtualResultRows(props: Props): ReactElement {
  const [generation, setGeneration] = useState({
    result: props.result, rows: props.result.rows, columns: props.result.columns,
    timezone: props.timezone, number: 0,
  });
  if (generation.result !== props.result || generation.rows !== props.result.rows ||
      generation.columns !== props.result.columns || generation.timezone !== props.timezone) {
    setGeneration({
      result: props.result, rows: props.result.rows, columns: props.result.columns,
      timezone: props.timezone, number: generation.number + 1,
    });
  }
  return <ResultWindow key={generation.number} {...props} />;
}

function ResultWindow({ result, timezone, onNotice }: Props): ReactElement {
  const scrollport = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLTableSectionElement>(null);
  const alive = useRef(true);
  const pendingScroll = useRef<number | null>(null);
  const followEnd = useRef(false);
  const [metrics, setMetrics] = useState<{ heights: ReadonlyMap<number, number>; width: number; font: string }>(
    () => ({ heights: new Map(), width: -1, font: '' }),
  );
  const heights = metrics.heights;
  const [headerHeight, setHeaderHeight] = useState(ESTIMATED_HEIGHT);
  const [range, setRange] = useState<Range>({ start: 0, end: Math.min(20, result.rows.length) });
  const offsets = useMemo(() => offsetsFor(result.rows.length, heights), [result.rows.length, heights]);

  const updateRange = useCallback((nextOffsets: readonly number[] = offsets, nextHeader = headerHeight): void => {
    const root = scrollport.current;
    if (!root || root.clientHeight <= 0) return;
    const first = rowAt(nextOffsets, Math.max(0, root.scrollTop - nextHeader));
    const last = rowAt(nextOffsets, Math.max(0, root.scrollTop + root.clientHeight - nextHeader));
    const start = Math.max(0, first - OVERSCAN);
    const end = Math.min(result.rows.length, start + MAX_MOUNTED_ROWS, Math.max(start + 1, last + 1 + OVERSCAN));
    setRange(previous => previous.start === start && previous.end === end ? previous : { start, end });
  }, [headerHeight, offsets, result.rows.length]);

  const measure = useCallback((fontChanged = false): void => {
    const root = scrollport.current;
    const head = heading.current;
    if (!alive.current || !root || !head || root.clientWidth <= 0 || root.clientHeight <= 0) return;
    const width = root.clientWidth;
    const css = window.getComputedStyle(root.querySelector('tbody > tr[data-result-index] > td') ?? root);
    const font = [css.fontFamily, css.fontSize, css.fontWeight, css.fontStyle, css.lineHeight, css.letterSpacing, css.wordSpacing].join('|');
    const reset = fontChanged || metrics.width !== width || metrics.font !== font;
    const measured = reset ? new Map<number, number>() : new Map(heights);
    const header = head.getBoundingClientRect();
    const nextHeader = Number.isFinite(header.height) && header.height > 0 ? header.height : headerHeight;
    const innerTop = root.getBoundingClientRect().top + root.clientTop;
    let anchor: { index: number; within: number } | null = null;
    let changed = reset || nextHeader !== headerHeight;
    for (const row of root.querySelectorAll<HTMLTableRowElement>('tbody > tr[data-result-index]')) {
      const index = Number(row.dataset.resultIndex);
      const rect = row.getBoundingClientRect();
      if (!Number.isSafeInteger(index) || index < 0 || index >= result.rows.length ||
          ![rect.top, rect.bottom, rect.height].every(Number.isFinite) || rect.height <= 0) continue;
      if (!anchor && rect.top <= innerTop && rect.bottom > innerTop) anchor = { index, within: innerTop - rect.top };
      if ((measured.get(index) ?? ESTIMATED_HEIGHT) !== rect.height) {
        measured.set(index, rect.height);
        changed = true;
      }
    }
    if (!changed) { updateRange(); return; }

    const nextOffsets = offsetsFor(result.rows.length, measured);
    const top = root.scrollTop;
    const atEnd = followEnd.current || (root.scrollHeight > root.clientHeight &&
      top + root.clientHeight >= root.scrollHeight - EPSILON);
    let nextTop = top;
    if (atEnd) nextTop = nextHeader + (nextOffsets[result.rows.length] ?? 0) - root.clientHeight;
    else if (anchor && header.bottom <= innerTop) nextTop = nextHeader + (nextOffsets[anchor.index] ?? 0) + anchor.within;
    // Keep the current visible anchor when measured natural heights replace estimates.
    pendingScroll.current = Math.max(0, nextTop);
    root.scrollTop = pendingScroll.current;
    setMetrics({ heights: measured, width, font });
    setHeaderHeight(nextHeader);
    updateRange(nextOffsets, nextHeader);
  }, [headerHeight, heights, metrics.font, metrics.width, result.rows.length, updateRange]);

  useLayoutEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  useLayoutEffect(() => {
    const root = scrollport.current;
    const head = heading.current;
    if (!root || !head) return;
    if (pendingScroll.current !== null) {
      root.scrollTop = pendingScroll.current;
      pendingScroll.current = null;
    }
    let active = true;
    const observe = (): void => { if (active && alive.current) measure(); };
    const fontUpdate = (): void => { if (active && alive.current) measure(true); };
    observe();
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(observe) : null;
    observer?.observe(root);
    observer?.observe(head);
    root.querySelectorAll<HTMLTableRowElement>('tbody > tr[data-result-index]').forEach(row => { observer?.observe(row); });
    window.addEventListener('resize', observe);
    const fonts = root.ownerDocument.fonts;
    fonts?.addEventListener('loadingdone', fontUpdate);
    return () => {
      active = false;
      observer?.disconnect();
      window.removeEventListener('resize', observe);
      fonts?.removeEventListener('loadingdone', fontUpdate);
    };
  }, [measure, range.start, range.end]);

  function visibleRows(): QueryResponse['rows'] | null {
    const root = scrollport.current;
    const head = heading.current;
    const body = root?.querySelector('tbody');
    if (!alive.current || !root?.isConnected || !head || !body || root.clientHeight <= 0 || root.clientWidth <= 0) return null;
    const box = root.getBoundingClientRect();
    const header = head.getBoundingClientRect();
    const data = body.getBoundingClientRect();
    if (![box.top, box.bottom, box.width, box.height, header.top, header.bottom, header.height, data.top, data.bottom, data.height].every(Number.isFinite) ||
        box.width <= 0 || box.height <= 0 || header.height <= 0 || data.height <= 0) return null;
    const scrollTop = root.scrollTop;
    const clientHeight = root.clientHeight;
    const clientWidth = root.clientWidth;
    const top = Math.max(box.top + root.clientTop, header.bottom, data.top);
    const bottom = Math.min(box.top + root.clientTop + clientHeight, data.bottom);
    if (!(bottom > top)) return null;
    const spacers = Array.from(root.querySelectorAll<HTMLTableRowElement>('tbody > tr[data-result-spacer]'));
    if (spacers.some(row => {
      const rect = row.getBoundingClientRect();
      return ![rect.top, rect.bottom, rect.height].every(Number.isFinite) ||
        (rect.height > 0 && rect.bottom > top && rect.top < bottom);
    })) return null;
    const visible: MeasuredRow[] = [];
    for (const row of root.querySelectorAll<HTMLTableRowElement>('tbody > tr[data-result-index]')) {
      const index = Number(row.dataset.resultIndex);
      const rect = row.getBoundingClientRect();
      if (!Number.isSafeInteger(index) || index < 0 || index >= result.rows.length ||
          ![rect.top, rect.bottom, rect.height].every(Number.isFinite) || rect.height <= 0) return null;
      if (rect.bottom > top && rect.top < bottom) visible.push({ index, top: rect.top, bottom: rect.bottom });
    }
    const first = visible[0];
    const last = visible[visible.length - 1];
    if (!first || !last || first.top > top || last.bottom < bottom) return null;
    for (let index = 1; index < visible.length; index += 1) {
      const previous = visible[index - 1];
      const current = visible[index];
      if (!previous || !current || current.index !== previous.index + 1 ||
          Math.abs(current.top - previous.bottom) > EPSILON) return null;
    }
    if (scrollTop !== root.scrollTop || clientHeight !== root.clientHeight || clientWidth !== root.clientWidth) return null;
    return result.rows.slice(first.index, last.index + 1);
  }

  async function copyVisible(): Promise<void> {
    const rows = visibleRows();
    if (!rows) { onNotice('当前可见行尚未稳定，请稍后再试。'); return; }
    const text = visiblePageCsv({ ...result, rows }, 1, rows.length);
    try {
      await navigator.clipboard.writeText(text);
      if (alive.current) onNotice('已复制当前可见行的 CSV 文本（公式前缀已安全处理）。');
    } catch {
      if (alive.current) onNotice('剪贴板不可用，请手动选择当前可见行文本。');
    }
  }

  const topHeight = offsets[range.start] ?? 0;
  const bottomHeight = (offsets[result.rows.length] ?? 0) - (offsets[range.end] ?? 0);
  return <Space direction="vertical" style={{ width: '100%' }}>
    <Button size="small" onClick={() => { void copyVisible(); }}>复制可见行 CSV</Button>
    <div ref={scrollport} role="region" aria-label="查询结果滚动区" tabIndex={0} onScroll={() => {
      const root = scrollport.current;
      if (root) followEnd.current = root.scrollHeight > root.clientHeight &&
        root.scrollTop + root.clientHeight >= root.scrollHeight - EPSILON;
      updateRange();
    }}
      style={{ height: 420, maxHeight: '70vh', overflow: 'auto', border: '1px solid #d9d9d9', overflowAnchor: 'none' }}>
      <table aria-label="查询结果" aria-rowcount={result.rows.length + 1}
        style={{ width: '100%', minWidth: Math.max(1, result.columns.length) * 160, tableLayout: 'fixed', borderCollapse: 'separate', borderSpacing: 0 }}>
        <thead ref={heading}><tr aria-rowindex={1}>{result.columns.map((column, index) =>
          <th key={index} scope="col" style={{ padding: '7px 8px', textAlign: 'left', verticalAlign: 'top', overflowWrap: 'anywhere', borderBottom: '1px solid #d9d9d9' }}>
            <ResultColumnHeading column={column} />
          </th>)}</tr></thead>
        <tbody>
          <tr aria-hidden="true" data-result-spacer="before" style={{ height: topHeight }}>
            <td colSpan={Math.max(1, result.columns.length)} style={{ height: topHeight, padding: 0, border: 0, fontSize: 0, lineHeight: 0 }} />
          </tr>
          {result.rows.slice(range.start, range.end).map((row, offset) => {
            const index = range.start + offset;
            return <tr key={index} data-result-index={index} aria-rowindex={index + 2} style={{ height: ESTIMATED_HEIGHT }}>
              {result.columns.map((column, columnIndex) => <td key={columnIndex}
                style={{ boxSizing: 'border-box', padding: '8px 8px 7px', lineHeight: '24px', verticalAlign: 'top', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', borderBottom: '1px solid #f0f0f0' }}>
                <ResultValue column={column} value={row[columnIndex]} timezone={timezone} />
              </td>)}
            </tr>;
          })}
          <tr aria-hidden="true" data-result-spacer="after" style={{ height: bottomHeight }}>
            <td colSpan={Math.max(1, result.columns.length)} style={{ height: bottomHeight, padding: 0, border: 0, fontSize: 0, lineHeight: 0 }} />
          </tr>
        </tbody>
      </table>
    </div>
  </Space>;
}
