import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { ResultValue } from './ResultValue';
import { visiblePageCsv } from './model';
import type { QueryResponse } from './model';

afterEach(cleanup);

it('groups returned ordinary numbers without changing exact strings or copied CSV values', () => {
  const result: QueryResponse = {
    query_id: '00000000-0000-4000-8000-000000000001',
    columns: [
      { name: '整数', type: 'INTEGER', masked: false },
      { name: '浮点', type: 'DOUBLE', masked: false },
      { name: '零', type: 'FLOAT', masked: false },
      { name: '科学记号', type: 'FLOAT', masked: false },
      { name: '文本', type: 'VARCHAR', masked: false },
      { name: '精确金额', type: 'DECIMAL(18,2)', masked: false },
      { name: '大整数', type: 'BIGINT', masked: false },
      { name: '已脱敏', type: 'VARCHAR', masked: true },
    ],
    rows: [[12345, -12345.6789, 0, 1e-7, '12345', '9007199254740993.25', '9007199254740993', '***12345']],
    row_count: 1,
    truncated: false,
    truncated_by: null,
    elapsed_ms: 1,
    applied: {
      datasets: [{ name: 'raw.orders', row_filtered: false, masked_columns: ['已脱敏'] }],
      filtered: false,
      summary: '',
    },
  };
  render(<>{result.columns.map((column, index) => <div key={column.name} data-testid={column.name}>
    <ResultValue column={column} value={result.rows[0]?.[index]} timezone="Asia/Shanghai" />
  </div>)}</>);
  expect(screen.getByTestId('整数').textContent).toBe('12,345');
  expect(screen.getByTestId('浮点').textContent).toBe('-12,345.6789');
  expect(screen.getByTestId('零').textContent).toBe('0');
  expect(screen.getByTestId('科学记号').textContent).toBe('1e-7');
  expect(screen.getByTestId('文本').textContent).toBe('12345');
  expect(screen.getByTestId('精确金额').textContent).toBe('9007199254740993.25');
  expect(screen.getByTestId('大整数').textContent).toBe('9007199254740993');
  expect(screen.getByTitle('已按你的权限脱敏').textContent).toBe('***12345');
  expect(visiblePageCsv(result, 1, 20)).toBe(
    '"整数","浮点","零","科学记号","文本","精确金额","大整数","已脱敏"\r\n' +
    '"12345","-12345.6789","0","1e-7","12345","9007199254740993.25","9007199254740993","***12345"',
  );
});
