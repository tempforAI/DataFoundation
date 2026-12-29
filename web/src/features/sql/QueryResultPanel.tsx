import { Alert, Button, Pagination, Space, Table, Typography } from 'antd';
import type { ReactElement } from 'react';
import { visiblePageCsv } from './model';
import { VirtualResultRows } from './VirtualResultRows';
import { ResultColumnHeading, ResultValue } from './ResultValue';
import type { QueryResponse } from './model';

type QueryResultPanelProps = {
  result: QueryResponse;
  timezone: string;
  page: number;
  onPageChange: (page: number) => void;
  onNotice: (message: string) => void;
  exportMaxRows?: number;
};

const PAGE_SIZE = 20;

// Return a direct Fragment so the surrounding Ant Design Space preserves its item spacing.
export function renderQueryResultPanel({ result, timezone, page, onPageChange, onNotice, exportMaxRows }: QueryResultPanelProps): ReactElement {
  async function copyPage(): Promise<void> {
    if (!result) return;
    try { await navigator.clipboard.writeText(visiblePageCsv(result, page, PAGE_SIZE)); onNotice('已复制当前页的 CSV 文本（公式前缀已安全处理）。'); }
    catch { onNotice('剪贴板不可用，请手动选择当前页文本。'); }
  }
  async function copyId(): Promise<void> {
    if (!result) return;
    try { await navigator.clipboard.writeText(result.query_id); onNotice('已复制查询编号。'); }
    catch { onNotice('剪贴板不可用，请手动复制查询编号。'); }
  }

  const truncationMessage = result.truncated_by === 'bytes' ? `结果体积超限，仅显示前 ${result.row_count} 行。`
    : result.truncated_by === 'rows' ? `结果超限，仅显示前 ${result.row_count} 行。`
    : `结果已截断，仅显示前 ${result.row_count} 行。`;
  const exportSuggestion = result.truncated === true && (result.truncated_by === 'rows' || result.truncated_by === 'bytes')
    && Number.isSafeInteger(result.row_count) && result.row_count >= 0
    && typeof exportMaxRows === 'number' && Number.isSafeInteger(exportMaxRows) && exportMaxRows > 0
    ? `可在工具栏导出，最多 ${new Intl.NumberFormat('zh-CN').format(exportMaxRows)} 行。` : undefined;

  if (result.rows.length > 200) return <>
    <Alert type="info" showIcon message={result.applied.summary} />
    {result.truncated && <Alert type="warning" showIcon message={truncationMessage} description={exportSuggestion} />}
    <Space wrap><Typography.Text>{result.truncated ? '仅显示' : '共'} {result.row_count} 行 · {result.elapsed_ms} ms</Typography.Text>
      <Button size="small" onClick={() => { void copyId(); }}>复制查询编号</Button></Space>
    <Typography.Text type="secondary" copyable={false}>查询编号：{result.query_id}</Typography.Text>
    <VirtualResultRows result={result} timezone={timezone} onNotice={onNotice} />
  </>;

  return <>
    <Alert type="info" showIcon message={result.applied.summary} />
    {result.truncated && <Alert type="warning" showIcon message={truncationMessage} description={exportSuggestion} />}
    <Space wrap><Typography.Text>{result.truncated ? '仅显示' : '共'} {result.row_count} 行 · {result.elapsed_ms} ms</Typography.Text>
      <Button size="small" onClick={() => { void copyId(); }}>复制查询编号</Button>
      <Button size="small" onClick={() => { void copyPage(); }}>复制当前页 CSV</Button></Space>
    <Typography.Text type="secondary" copyable={false}>查询编号：{result.query_id}</Typography.Text>
    <Table size="small" scroll={{ x: 'max-content' }} pagination={false}
      dataSource={result.rows.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE).map((row, index) => ({ row, index }))} rowKey="index"
      columns={result.columns.map((column, index) => ({
        key: index, title: <ResultColumnHeading column={column} />,
        render: (_value: unknown, record: { row: unknown[] }) => <ResultValue column={column} value={record.row[index]} timezone={timezone} />,
      }))} />
    <Pagination pageSize={PAGE_SIZE} current={page} total={result.rows.length} showSizeChanger={false} onChange={onPageChange} />
  </>;
}
