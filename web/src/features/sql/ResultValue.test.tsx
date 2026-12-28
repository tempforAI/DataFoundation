import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { ResultColumnHeading, ResultValue } from './ResultValue';
import type { QueryResponse } from './model';

const timezone = 'Asia/Shanghai';
const column = (name: string, type: string, masked = false): QueryResponse['columns'][number] => ({ name, type, masked });

afterEach(cleanup);

it('displays returned zoned instants in business time and keeps dates and local timestamps unchanged', () => {
  const zoned = column('完成时刻', 'TIMESTAMP WITH TIME ZONE');
  const local = column('设备本地时间', 'TIMESTAMP');
  render(<>
    <ResultColumnHeading column={zoned} />
    <ResultValue column={zoned} value="2026-12-24T18:00:00+00:00" timezone={timezone} />
    <ResultColumnHeading column={local} />
    <ResultValue column={local} value="2026-12-24T18:00:00.123456" timezone={timezone} />
    <ResultValue column={column('日期', 'DATE')} value="2026-12-24" timezone={timezone} />
  </>);
  expect(screen.getByText('2026-12-25 02:00:00')).toBeTruthy();
  expect(screen.getByText('2026-12-24T18:00:00.123456')).toBeTruthy();
  expect(screen.getByText('2026-12-24')).toBeTruthy();
  expect(screen.getByTitle('数据源本地时间，未换算').textContent).toBe('本地时间');
});

it('labels only real float wire sentinels and preserves ordinary and masked strings', () => {
  const measure = column('测量', 'DOUBLE');
  const masked = column('脱敏字段', 'VARCHAR', true);
  render(<>
    <ResultValue column={measure} value="NaN" timezone={timezone} />
    <ResultValue column={measure} value="Infinity" timezone={timezone} />
    <ResultValue column={measure} value="-Infinity" timezone={timezone} />
    <ResultValue column={column('说明', 'VARCHAR')} value="Infinity" timezone={timezone} />
    <ResultColumnHeading column={masked} />
    <ResultValue column={masked} value="NaN" timezone={timezone} />
  </>);
  const sentinels = screen.getAllByTitle('数值不是有限数');
  expect(sentinels).toHaveLength(3);
  expect(sentinels.every(item => item.textContent === '—')).toBe(true);
  expect(screen.getByText('Infinity')).toBeTruthy();
  expect(screen.getByText('脱敏')).toBeTruthy();
  expect(screen.getByTitle('已按你的权限脱敏').textContent).toBe('NaN');
});

it('keeps exact numeric strings and distinguishes the returned null from an empty string', () => {
  const decimal = '12345678901234.012345';
  const large = '9007199254740993';
  const text = column('文本', 'VARCHAR');
  render(<>
    <ResultValue column={column('金额', 'DECIMAL(20,6)')} value={decimal} timezone={timezone} />
    <ResultValue column={column('计数', 'BIGINT')} value={large} timezone={timezone} />
    <ResultValue column={text} value={null} timezone={timezone} />
    <ResultValue column={text} value="" timezone={timezone} />
  </>);
  expect(screen.getByText(decimal)).toBeTruthy();
  expect(screen.getByText(large)).toBeTruthy();
  expect(screen.getByText('(空)')).toBeTruthy();
  expect(screen.getByText('(空字符串)')).toBeTruthy();
});
