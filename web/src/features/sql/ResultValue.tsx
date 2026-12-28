import { Space, Tag, Typography } from 'antd';
import type { ReactElement } from 'react';
import { businessTime } from '../../shared/format';
import { display } from './model';
import type { QueryResponse } from './model';

type Column = QueryResponse['columns'][number];

const LOCAL_TIMESTAMPS = new Set(['TIMESTAMP', 'TIMESTAMP_S', 'TIMESTAMP_MS', 'TIMESTAMP_NS', 'TIMESTAMP WITHOUT TIME ZONE']);
const ZONED_TIMESTAMPS = new Set(['TIMESTAMP WITH TIME ZONE', 'TIMESTAMPTZ']);
const INTEGER_TYPES = new Set(['TINYINT', 'SMALLINT', 'INTEGER', 'BIGINT', 'UTINYINT', 'USMALLINT', 'UINTEGER']);
const FLOAT_TYPES = new Set(['FLOAT', 'DOUBLE', 'REAL', 'DOUBLE PRECISION']);
const NON_FINITE = new Set(['NaN', 'Infinity', '-Infinity']);

function groupedNumber(value: number): string {
  const text = String(value);
  if (!/^-?\d+(?:\.\d+)?$/.test(text)) return text;
  const point = text.indexOf('.');
  const integer = point < 0 ? text : text.slice(0, point);
  const fraction = point < 0 ? '' : text.slice(point);
  return integer.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + fraction;
}

function validInstant(value: string): boolean {
  const parts = /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.exec(value);
  if (parts === null) return false;
  const day = parts[1];
  const midnight = Date.parse(day + 'T00:00:00Z');
  return Number.isFinite(midnight) && Number.isFinite(Date.parse(value)) && new Date(midnight).toISOString().slice(0, 10) === day;
}

export function ResultColumnHeading({ column }: { column: Column }): ReactElement {
  return <Space wrap>{column.name}<Typography.Text type="secondary">{column.type}</Typography.Text>
    {column.masked && <Tag color="orange">脱敏</Tag>}
    {!column.masked && LOCAL_TIMESTAMPS.has(column.type) && <Tag title="数据源本地时间，未换算">本地时间</Tag>}
  </Space>;
}

export function ResultValue({ column, value, timezone }: { column: Column; value: unknown; timezone: string }): ReactElement {
  // Masked text always keeps the existing display and tooltip.
  if (column.masked) return <span title="已按你的权限脱敏">{display(value)}</span>;
  if (value === null || value === '') return <Typography.Text type="secondary">{display(value)}</Typography.Text>;
  if (typeof value === 'string' && FLOAT_TYPES.has(column.type) && NON_FINITE.has(value)) {
    return <span title="数值不是有限数">—</span>;
  }
  if (typeof value === 'string' && ZONED_TIMESTAMPS.has(column.type) && validInstant(value)) {
    return <span>{businessTime(value, timezone, true)}</span>;
  }
  if (typeof value === 'number' && Number.isFinite(value) &&
      (FLOAT_TYPES.has(column.type) || (INTEGER_TYPES.has(column.type) && Number.isSafeInteger(value)))) {
    return <span>{groupedNumber(value)}</span>;
  }
  // DATE, naive timestamps, decimal and large integer strings remain unchanged.
  return <span>{display(value)}</span>;
}
