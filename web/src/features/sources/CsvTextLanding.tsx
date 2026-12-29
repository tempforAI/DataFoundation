import { Alert, Button, Space, Typography } from 'antd';
import type { ReactElement } from 'react';
import type { components } from '../../api/schema';

type FileVersionResult = components['schemas']['FileVersionResponse'];
export type TextLandingColumn = { name: string; logicalType: string };

/** Only the complete canonical column descriptors returned by the CSV parser. */
export function readTextLandingColumns(file: FileVersionResult): TextLandingColumn[] | null {
  if (file.format !== 'csv' || file.status !== 'ready' || file.original_deleted_at !== null
    || !Array.isArray(file.sheets) || file.sheets.length !== 1) return null;
  const sheet = file.sheets[0];
  if (!sheet || sheet.name !== 'CSV' || sheet.selected !== true || sheet.hidden !== false
    || typeof sheet.rows !== 'number' || !Number.isSafeInteger(sheet.rows) || sheet.rows < 0 || sheet.rows > 2_000_000
    || typeof sheet.cols !== 'number' || !Number.isSafeInteger(sheet.cols) || sheet.cols < 1 || sheet.cols > 500
    || !Array.isArray(sheet.columns) || sheet.columns.length !== sheet.cols) return null;
  const names = new Set<string>();
  const columns: TextLandingColumn[] = [];
  for (const value of sheet.columns as unknown[]) {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return null;
    const column = value as Record<string, unknown>;
    if (Object.keys(column).length !== 3 || !Object.hasOwn(column, 'name') ||
      !Object.hasOwn(column, 'type') || !Object.hasOwn(column, 'logical_type')) return null;
    if (typeof column.name !== 'string' || !/^[a-z][a-z0-9_]{0,62}$/.test(column.name)
      || names.has(column.name) || typeof column.type !== 'string' || typeof column.logical_type !== 'string') return null;
    const { type, logical_type: logicalType } = column;
    const decimal = /^decimal\(([1-9][0-9]?),([0-9]|[1-9][0-9]?)\)$/.exec(logicalType);
    if (type === 'decimal') {
      if (!decimal || Number(decimal[1]) > 38 || Number(decimal[2]) > Number(decimal[1])) return null;
    } else if (!['integer', 'float', 'boolean', 'date', 'timestamp', 'string'].includes(type) || type !== logicalType) return null;
    names.add(column.name);
    if (type !== 'string') columns.push({ name: column.name, logicalType });
  }
  return columns;
}

export function CsvTextLanding({ columns, selected, stale, disabled, onChange }: {
  columns: TextLandingColumn[] | null; selected: string | null; stale: boolean; disabled: boolean;
  onChange: (name: string | null) => void;
}): ReactElement {
  return <Space direction="vertical">
    <Typography.Text>仅首次落地时，把所选的一列按文本保存；不会更改原文件、预览推断或已有数据。</Typography.Text>
    <Typography.Text>空值仍为空值，已截短的内容不会恢复。其他列保持原推断类型。</Typography.Text>
    {stale && <Alert type="warning" message="文本校正选择已失效，请按当前预览重新选择列，或明确取消文本校正。" />}
    {columns !== null && <label>
      按文本落地的列{' '}
      <select aria-label="按文本落地的列" disabled={disabled} value={stale ? '__stale__' : selected ?? ''}
        onChange={(event) => onChange(event.target.value === '' ? null : event.target.value)}>
        {stale && <option value="__stale__" disabled>请重新选择本次预览列</option>}
        <option value="">不校正</option>
        {columns.map((column) => <option key={column.name} value={column.name}>
          {column.name + ' · ' + column.logicalType + ' → 文本（string）'}
        </option>)}
      </select>
    </label>}
    {selected !== null && <Button disabled={disabled} onClick={() => onChange(null)}>取消文本校正</Button>}
  </Space>;
}
