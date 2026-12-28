import { Alert, Button, Modal, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { buildCsvReparseOptions, CSV_DELIMITERS, CSV_ENCODINGS, csvReparseChanged, readCsvReparseOptions } from './csvReparse';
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
  const [edits, setEdits] = useState(() => before ? { encoding: before.encoding, delimiter: before.delimiter } : null);
  const [confirming, setConfirming] = useState(false);
  const after = edits ? buildCsvReparseOptions(stored, edits) : null;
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
      </ul>
      <Typography.Paragraph>其余已保存选项保持不变：表头 {before.header ? '是' : '否'}；跳过行数 {before.skip_rows}；格式 {before.format === null ? '自动识别' : before.format}；工作表选择为空。</Typography.Paragraph>
    </Modal>;
  }
  return <Modal open title="修改 CSV 解析选项" onCancel={onCancel} footer={<Space>
    <Button onClick={onCancel}>取消</Button>
    <Button type="primary" disabled={!changed} onClick={() => setConfirming(true)}>核对修改</Button>
  </Space>}>
    <Space direction="vertical">
      <Alert type="info" message="只修改编码和分隔符，保留其余已保存选项。请核对后再确认提交。" />
      <label>CSV 编码 <select aria-label="CSV 编码" value={edits.encoding}
        onChange={(event) => setEdits({ ...edits, encoding: event.target.value as typeof edits.encoding })}>
        {CSV_ENCODINGS.map((value) => <option key={value} value={value}>{encodingName(value)}</option>)}
      </select></label>
      <label>CSV 分隔符 <select aria-label="CSV 分隔符" value={edits.delimiter}
        onChange={(event) => setEdits({ ...edits, delimiter: event.target.value as typeof edits.delimiter })}>
        {CSV_DELIMITERS.map((value) => <option key={value} value={value}>{delimiterName(value)}</option>)}
      </select></label>
    </Space>
  </Modal>;
}
