import { Alert, Button, Modal, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { buildCsvReparseOptions, CSV_DELIMITERS, CSV_ENCODINGS, csvReparseChanged, parseCsvSkipRowsInput, readCsvReparseOptions } from './csvReparse';
import type { CsvReparseOptions } from './csvReparse';

type Props = {
  stored: unknown;
  onCancel: () => void;
  onRefresh: () => void;
  onConfirm: (options: CsvReparseOptions) => void;
};
const DELIMITER_NAMES: Record<string, string> = {
  auto: '自动检测', ',': '逗号 (,)', ';': '分号 (;)', '\t': '制表符', '|': '竖线 (|)',
};
const delimiterName = (value: string): string => DELIMITER_NAMES[value] ?? value;
const encodingName = (value: string): string => value === 'auto' ? '自动检测' : value;

export function CsvReparseDialog({ stored, onCancel, onRefresh, onConfirm }: Props): ReactElement {
  const before = readCsvReparseOptions(stored);
  const [edits, setEdits] = useState(() => before ? {
    encoding: before.encoding, delimiter: before.delimiter,
    skip_rows: String(before.skip_rows), header: before.header,
  } : null);
  const [confirming, setConfirming] = useState(false);
  const skipRows = edits ? parseCsvSkipRowsInput(edits.skip_rows) : null;
  const after = edits && skipRows !== null
    ? buildCsvReparseOptions(stored, { ...edits, skip_rows: skipRows }) : null;
  if (before === null || edits === null) {
    return <Alert type="warning" message="保存的 CSV 解析选项不完整或不受支持，请刷新核对。"
      action={<Button onClick={onCancel}>关闭</Button>} />;
  }
  const changed = after !== null && csvReparseChanged(before, after);
  if (confirming && after !== null && changed) {
    return <Modal open title="确认重新解析" onCancel={onCancel} footer={<Space>
      <Button onClick={onRefresh}>刷新并重新核对</Button>
      <Button onClick={onCancel}>取消</Button>
      <Button onClick={() => setConfirming(false)}>返回修改</Button>
      <Button type="primary" onClick={() => onConfirm(after)}>确认重新解析</Button>
    </Space>}>
      <Alert type="warning" message="将重新解析当前文件版本；提交成功不等于解析完成，不会自动落地。" />
      <ul aria-label="解析选项修改清单">
        <li>编码：{encodingName(before.encoding)} → {encodingName(after.encoding)}</li>
        <li>分隔符：{delimiterName(before.delimiter)} → {delimiterName(after.delimiter)}</li>
        <li>跳过开头的记录数：{before.skip_rows} → {after.skip_rows}</li>
        <li>表头：{before.header ? '是' : '否'} → {after.header ? '是' : '否'}</li>
      </ul>
      <Typography.Paragraph>其余已保存选项保持不变：格式 {before.format === null ? '自动识别' : before.format}；工作表选择为空。</Typography.Paragraph>
    </Modal>;
  }
  return <Modal open title="修改 CSV 解析选项" onCancel={onCancel} footer={<Space>
    <Button onClick={onCancel}>取消</Button>
    <Button type="primary" disabled={!changed} onClick={() => setConfirming(true)}>核对修改</Button>
  </Space>}>
    <Space direction="vertical">
      <Alert type="info" message="可修改编码、分隔符、跳过记录数和表头；保留已保存的格式和工作表选择。请核对后再确认提交。" />
      <label>CSV 编码 <select aria-label="CSV 编码" value={edits.encoding}
        onChange={(event) => setEdits({ ...edits, encoding: event.target.value as typeof edits.encoding })}>
        {CSV_ENCODINGS.map((value) => <option key={value} value={value}>{encodingName(value)}</option>)}
      </select></label>
      <label>CSV 分隔符 <select aria-label="CSV 分隔符" value={edits.delimiter}
        onChange={(event) => setEdits({ ...edits, delimiter: event.target.value as typeof edits.delimiter })}>
        {CSV_DELIMITERS.map((value) => <option key={value} value={value}>{delimiterName(value)}</option>)}
      </select></label>
      <label>跳过开头的记录数 <input type="text" inputMode="numeric" aria-label="跳过开头的记录数"
        aria-invalid={skipRows === null} value={edits.skip_rows}
        onChange={(event) => setEdits({ ...edits, skip_rows: event.target.value })} /></label>
      {skipRows === null && <Typography.Text type="danger" role="alert">跳过记录数须为 0 到 100 的整数。</Typography.Text>}
      <label><input type="checkbox" aria-label="将跳过后的首条非空记录作为表头" checked={edits.header}
        onChange={(event) => setEdits({ ...edits, header: event.target.checked })} /> 将跳过后的首条非空记录作为表头</label>
      <Typography.Paragraph>CSV 按逻辑记录跳过；引号内换行仍属于同一条记录，不另计数。启用表头时，使用跳过后的首条非空记录。可跳过 0 到 100 条记录。不启用表头时，首条非空记录保留为数据，列名按 col_1、col_2 等生成。</Typography.Paragraph>
    </Space>
  </Modal>;
}
