import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Space } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { renderQueryResultPanel } from './QueryResultPanel';
import type { QueryResponse } from './model';

const QUERY_ID = '00000000-0000-4000-8000-000000000501';
const NEXT_QUERY_ID = '00000000-0000-4000-8000-000000000502';
const timezone = 'Asia/Shanghai';
const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
const writeText = vi.fn<(text: string) => Promise<void>>();
const network = vi.fn<() => Promise<never>>();

function names(first: number, last: number): string[] {
  return Array.from({ length: last - first + 1 }, (_, index) => '合成行-' + String(first + index).padStart(2, '0'));
}

function fixture(overrides: Partial<QueryResponse> = {}): QueryResponse {
  return {
    query_id: QUERY_ID,
    columns: [{ name: '行标识', type: 'VARCHAR', masked: false }],
    rows: names(1, 43).map(name => [name]),
    row_count: 43,
    elapsed_ms: 17,
    truncated: false,
    truncated_by: null,
    applied: {
      summary: '已返回投影：普通合成数据。',
      filtered: false,
      datasets: [{ name: 'demo.synthetic_display', row_filtered: false, masked_columns: [] }],
    },
    ...overrides,
  };
}

function ControlledPanel({ result }: { result: QueryResponse }): ReactElement {
  const [page, setPage] = useState(1);
  const [notice, setNotice] = useState('');
  return <>
    <Space direction="vertical" style={{ width: '100%' }}>
      {renderQueryResultPanel({ result, timezone, page, onPageChange: setPage, onNotice: setNotice })}
    </Space>
    <output aria-label="本地提示">{notice}</output>
  </>;
}

function shownNames(): string[] {
  return Array.from(screen.getByRole('table').querySelectorAll<HTMLTableRowElement>('tbody > tr[data-row-key]'))
    .map(row => row.cells[0]?.textContent ?? '');
}

function pageCsv(first: number, last: number): string {
  return ['"行标识"', ...names(first, last).map(name => '"' + name + '"')].join('\r\n');
}

beforeEach(() => {
  writeText.mockReset().mockResolvedValue(undefined);
  network.mockReset().mockImplementation(async () => { throw new Error('The result panel must not request data'); });
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  vi.stubGlobal('fetch', network);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});

afterEach(() => {
  try { expect(network).not.toHaveBeenCalled(); }
  finally {
    cleanup();
    if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor);
    else Reflect.deleteProperty(navigator, 'clipboard');
    vi.unstubAllGlobals();
  }
});

it('preserves the original 20, 20 and 3 returned rows through real pagination and back', async () => {
  render(<ControlledPanel result={fixture()} />);
  expect(shownNames()).toEqual(names(1, 20));
  expect(screen.getByText('已返回投影：普通合成数据。')).toBeTruthy();
  expect(screen.getByText('共 43 行 · 17 ms')).toBeTruthy();
  expect(screen.getByText('查询编号：' + QUERY_ID)).toBeTruthy();
  fireEvent.click(screen.getByTitle('2'));
  await waitFor(() => expect(shownNames()).toEqual(names(21, 40)));
  expect(screen.queryByText('合成行-01')).toBeNull();
  expect(screen.queryByText('合成行-43')).toBeNull();
  fireEvent.click(screen.getByTitle('3'));
  await waitFor(() => expect(shownNames()).toEqual(names(41, 43)));
  expect(screen.queryByText('合成行-21')).toBeNull();
  fireEvent.click(screen.getByTitle('2'));
  await waitFor(() => expect(shownNames()).toEqual(names(21, 40)));
  fireEvent.click(screen.getByTitle('1'));
  await waitFor(() => expect(shownNames()).toEqual(names(1, 20)));
  expect(writeText).not.toHaveBeenCalled();
});

it('copies the exact original CSV for each current page without adjacent rows', async () => {
  render(<ControlledPanel result={fixture()} />);
  const pages = [[1, 1, 20], [2, 21, 40], [3, 41, 43]] as const;
  for (const [page, first, last] of pages) {
    if (page !== 1) fireEvent.click(screen.getByTitle(String(page)));
    await waitFor(() => expect(shownNames()).toEqual(names(first, last)));
    fireEvent.click(screen.getByRole('button', { name: '复制当前页 CSV' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(page));
    expect(writeText).toHaveBeenNthCalledWith(page, pageCsv(first, last));
    await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
      .toBe('已复制当前页的 CSV 文本（公式前缀已安全处理）。'));
    expect(shownNames()).toEqual(names(first, last));
  }
});

it('copies the supplied query identifier and retains its original notice', async () => {
  render(<ControlledPanel result={fixture()} />);
  fireEvent.click(screen.getByRole('button', { name: '复制查询编号' }));
  await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
  expect(writeText).toHaveBeenCalledWith(QUERY_ID);
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent).toBe('已复制查询编号。'));
  expect(shownNames()).toEqual(names(1, 20));
});

it.each([
  { button: '复制当前页 CSV', notice: '剪贴板不可用，请手动选择当前页文本。' },
  { button: '复制查询编号', notice: '剪贴板不可用，请手动复制查询编号。' },
])('retains the original unavailable-clipboard notice for $button', async ({ button, notice }) => {
  writeText.mockRejectedValueOnce(new Error('Synthetic clipboard unavailable'));
  render(<ControlledPanel result={fixture()} />);
  fireEvent.click(screen.getByRole('button', { name: button }));
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent).toBe(notice));
  expect(writeText).toHaveBeenCalledTimes(1);
  expect(shownNames()).toEqual(names(1, 20));
});

it('keeps projected masking, null, empty, exact numbers and time display with unchanged CSV encoding', async () => {
  const memo = '逗号,引号"与换行\n下一段';
  const result = fixture({
    columns: [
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
    rows: [['138****1111', null, '', 12345, '12345678901234.012345', '2026-12-24T18:00:00+00:00',
      '2026-12-24T18:00:00.123456', '2026-12-24', memo, '=1+1']],
    row_count: 1,
    applied: {
      summary: '已返回投影：contact 已脱敏。',
      filtered: false,
      datasets: [{ name: 'demo.synthetic_display', row_filtered: false, masked_columns: ['contact'] }],
    },
  });
  render(<ControlledPanel result={result} />);
  expect(screen.getByText('已返回投影：contact 已脱敏。')).toBeTruthy();
  expect(screen.getByText('脱敏')).toBeTruthy();
  expect(screen.getByTitle('已按你的权限脱敏').textContent).toBe('138****1111');
  expect(screen.getByText('(空)')).toBeTruthy();
  expect(screen.getByText('(空字符串)')).toBeTruthy();
  expect(screen.getByText('12,345')).toBeTruthy();
  expect(screen.getByText('12345678901234.012345')).toBeTruthy();
  expect(screen.getByText('2026-12-25 02:00:00')).toBeTruthy();
  expect(screen.getByText('2026-12-24T18:00:00.123456')).toBeTruthy();
  const localHeaders = screen.getAllByRole('columnheader')
    .filter(header => header.textContent?.includes('local') && header.textContent.includes('TIMESTAMP'));
  expect(localHeaders).toHaveLength(1);
  const localLabels = screen.getAllByTitle('数据源本地时间，未换算');
  expect(localLabels.map(label => label.textContent)).toEqual(['本地时间', '本地时间']);
  expect(localLabels.filter(label => localHeaders[0]?.contains(label))).toHaveLength(1);
  const measured = localLabels.filter(label => label.closest('tr.ant-table-measure-row[aria-hidden="true"]'));
  expect(measured).toHaveLength(1);
  expect(measured[0]?.closest('th')?.textContent).toContain('local');
  expect(screen.getByText('2026-12-24')).toBeTruthy();
  expect(screen.getByRole('table').textContent).toContain(memo);
  expect(screen.getByText('=1+1')).toBeTruthy();
  expect(screen.queryByText("'=1+1")).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '复制当前页 CSV' }));
  await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
  expect(writeText).toHaveBeenCalledWith(
    '"contact","nullable","empty","integer","amount","instant","local","day","memo","literal"\r\n' +
    '"138****1111","","(空字符串)","12345","12345678901234.012345","2026-12-24T18:00:00+00:00","2026-12-24T18:00:00.123456","2026-12-24","逗号,引号""与换行\n下一段","\'=1+1"',
  );
});

it.each([
  { truncated_by: 'rows' as const, message: '结果超限，仅显示前 43 行。' },
  { truncated_by: 'bytes' as const, message: '结果体积超限，仅显示前 43 行。' },
])('retains the original $truncated_by truncation notice and returned count', ({ truncated_by, message }) => {
  render(<ControlledPanel result={fixture({ truncated: true, truncated_by })} />);
  expect(screen.getByText(message)).toBeTruthy();
  expect(screen.getByText('仅显示 43 行 · 17 ms')).toBeTruthy();
  expect(screen.getByText('已返回投影：普通合成数据。')).toBeTruthy();
  expect(screen.getByText('查询编号：' + QUERY_ID)).toBeTruthy();
  expect(shownNames()).toEqual(names(1, 20));
  expect(writeText).not.toHaveBeenCalled();
});

it('keeps an empty returned result empty and copies only its existing column header', async () => {
  render(<ControlledPanel result={fixture({ rows: [], row_count: 0 })} />);
  expect(shownNames()).toEqual([]);
  expect(screen.getByText('共 0 行 · 17 ms')).toBeTruthy();
  expect(screen.getByText('查询编号：' + QUERY_ID)).toBeTruthy();
  expect(screen.queryByText('合成行-01')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '复制当前页 CSV' }));
  await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
  expect(writeText).toHaveBeenCalledWith('"行标识"');
  await waitFor(() => expect(screen.getByLabelText('本地提示').textContent)
    .toBe('已复制当前页的 CSV 文本（公式前缀已安全处理）。'));
});

it('uses only the newly supplied projection and identifier after a controlled rerender', async () => {
  const oldResult = fixture({ rows: [['先前已返回行']], row_count: 1 });
  const nextResult = fixture({ query_id: NEXT_QUERY_ID, rows: [['当前已返回行']], row_count: 1 });
  const onPageChange = vi.fn<(page: number) => void>();
  const onNotice = vi.fn<(message: string) => void>();
  const page = render(renderQueryResultPanel({ result: oldResult, timezone, page: 1, onPageChange, onNotice }));
  fireEvent.click(screen.getByRole('button', { name: '复制当前页 CSV' }));
  await waitFor(() => expect(writeText).toHaveBeenNthCalledWith(1, '"行标识"\r\n"先前已返回行"'));
  page.rerender(renderQueryResultPanel({ result: nextResult, timezone, page: 1, onPageChange, onNotice }));
  expect(screen.queryByText('先前已返回行')).toBeNull();
  expect(screen.getByText('当前已返回行')).toBeTruthy();
  expect(screen.getByText('查询编号：' + NEXT_QUERY_ID)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: '复制当前页 CSV' }));
  await waitFor(() => expect(writeText).toHaveBeenNthCalledWith(2, '"行标识"\r\n"当前已返回行"'));
  fireEvent.click(screen.getByRole('button', { name: '复制查询编号' }));
  await waitFor(() => expect(writeText).toHaveBeenNthCalledWith(3, NEXT_QUERY_ID));
  expect(writeText).toHaveBeenCalledTimes(3);
  expect(onPageChange).not.toHaveBeenCalled();
  expect(onNotice).toHaveBeenLastCalledWith('已复制查询编号。');
});

it('keeps the original result sections in separate ordered items of the real vertical Space', () => {
  const ordinary = fixture();
  const view = render(<ControlledPanel result={{ ...ordinary, truncated: true, truncated_by: 'rows' }} />);
  function check(separateWarning: boolean): void {
    const space = view.container.firstElementChild;
    if (!(space instanceof HTMLElement)) throw new Error('Expected the surrounding result Space');
    expect(space.classList.contains('ant-space-vertical')).toBe(true);
    const slots = Array.from(space.children);
    const expected = [
      screen.getByText(ordinary.applied.summary),
      ...(separateWarning ? [screen.getByText('结果超限，仅显示前 43 行。')] : []),
      screen.getByRole('button', { name: '复制当前页 CSV' }),
      screen.getByText('查询编号：' + QUERY_ID),
      screen.getByRole('table'),
      screen.getByTitle('2'),
    ];
    expect(slots).toHaveLength(expected.length);
    expected.forEach((element, index) => {
      expect(slots[index]?.classList.contains('ant-space-item')).toBe(true);
      expect(slots[index]?.contains(element)).toBe(true);
    });
  }
  check(true);
  view.rerender(<ControlledPanel result={ordinary} />);
  check(false);
  expect(writeText).not.toHaveBeenCalled();
});
