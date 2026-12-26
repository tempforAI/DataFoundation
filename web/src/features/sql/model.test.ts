import { describe, expect, it } from 'vitest';
import { display, exportAllowed, newQueryId, restoreTabs, safeDownloadPath, visiblePageCsv } from './model';
import type { QueryResponse } from './model';

const ID = '00000000-0000-4000-8000-000000000001';
const result: QueryResponse = {
  query_id: ID, columns: [{ name: 'phone', type: 'VARCHAR', masked: true }, { name: 'literal', type: 'VARCHAR', masked: false }],
  rows: [['138****1111', '=1+1'], ['139****2222', 'other']], row_count: 2, truncated: true,
  truncated_by: 'rows', elapsed_ms: 5,
  applied: { filtered: true, summary: '服务端权限说明', datasets: [{ name: 'raw.orders', row_filtered: true, masked_columns: ['phone'] }] },
};
describe('SQL frontend safety', () => {
  it('copies only the current shown page and protects formula cells', () => {
    expect(visiblePageCsv(result, 1, 1)).toBe('"phone","literal"\r\n"138****1111","\'=1+1"');
    expect(visiblePageCsv(result, 2, 1)).not.toContain('138****1111');
    expect(display(null)).toBe('(空)');
    expect(display('')).toBe('(空字符串)');
  });
  it('only exposes actual eligible export and same-ID one-time download', () => {
    expect(exportAllowed(result, new Map([['raw.orders', ['query']]]), true)).toBe(false);
    expect(exportAllowed(result, new Map([['raw.orders', ['export']]]), false)).toBe(false);
    expect(exportAllowed(result, new Map([['raw.orders', ['export']]]), true)).toBe(true);
    const url = `/api/v1/exports/${ID}/download?token=synthetic`;
    expect(safeDownloadPath(url, ID)).toBe(url);
    expect(safeDownloadPath('https://evil.invalid' + url, ID)).toBeNull();
    expect(safeDownloadPath(url + '&token=duplicate', ID)).toBeNull();
    expect(safeDownloadPath(url + '&redirect=evil', ID)).toBeNull();
  });
  it('uses UUIDv4 and restores only known SQL text tabs', () => {
    expect(newQueryId()).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(restoreTabs(JSON.stringify(['SELECT 1', { result: 'private' }]))).toEqual([{ id: '1', sql: 'SELECT 1' }]);
    expect(restoreTabs('broken')).toEqual([]);
    expect(restoreTabs(JSON.stringify(Array.from({ length: 15 }, () => 'SELECT 1')))).toHaveLength(10);
  });
});
