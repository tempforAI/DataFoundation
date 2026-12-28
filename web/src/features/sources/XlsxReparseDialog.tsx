import { Alert, Button, Checkbox, Modal, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { buildXlsxReparse } from './xlsxReparse';
import type { XlsxReparse, XlsxReparseOptions } from './xlsxReparse';

type Props = {
  before: XlsxReparse;
  onCancel: () => void;
  onRefresh: () => void;
  onConfirm: (options: XlsxReparseOptions) => void;
};

export function XlsxReparseDialog({ before, onCancel, onRefresh, onConfirm }: Props): ReactElement {
  const [selected, setSelected] = useState<string[]>(() => [...before.selected]);
  const [confirming, setConfirming] = useState(false);
  const after = buildXlsxReparse(before, selected);
  const visible = before.inventory.filter((sheet) => !sheet.hidden);
  const selectedCount = selected.length;
  const withinLimit = selectedCount >= 1 && selectedCount <= 20;
  const originalList = <ul aria-label="原解析工作表">{before.selected.map((name) => <li key={name}>{name}</li>)}</ul>;
  if (confirming && after !== null) {
    return <Modal open title="确认重新解析" onCancel={onCancel} footer={<Space>
      <Button onClick={onRefresh}>刷新并重新核对</Button>
      <Button onClick={onCancel}>取消</Button>
      <Button onClick={() => setConfirming(false)}>返回修改</Button>
      <Button type="primary" onClick={() => onConfirm(after)}>确认重新解析</Button>
    </Space>}>
      <Alert type="warning" message="只重新解析以下可见工作表，保留其余已保存配置；提交不等于完成，不会自动落地。" />
      <Typography.Title level={5}>原解析工作表（{before.selected.length} 张）</Typography.Title>
      {originalList}
      <Typography.Title level={5}>本次解析工作表（{after.sheets.length} 张）</Typography.Title>
      <ul aria-label="本次解析工作表">{after.sheets.map((name) => <li key={name}>{name}</li>)}</ul>
      <Typography.Paragraph>原编码、分隔符、表头、跳过行数和格式选项保持不变。</Typography.Paragraph>
    </Modal>;
  }
  return <Modal open title="改选 XLSX 解析工作表" onCancel={onCancel} footer={<Space>
    <Button onClick={onCancel}>取消</Button>
    <Button type="primary" disabled={after === null} onClick={() => setConfirming(true)}>核对工作表选择</Button>
  </Space>}>
    <Space direction="vertical" style={{ width: '100%' }}>
      <Alert type="info" message="仅可选择当前清单中的可见工作表，一次 1–20 张；不会把隐藏或未返回的工作表列入本次解析。" />
      <Typography.Text>原解析工作表</Typography.Text>
      {originalList}
      <Typography.Text>已选择 {selectedCount} 张工作表</Typography.Text>
      {!withinLimit && <Alert type="warning" message="请选择 1–20 张工作表；超出时不会自动丢弃任何选择。" />}
      {withinLimit && after === null && <Typography.Text>当前选择与原解析范围相同，无需重新提交。</Typography.Text>}
      <Space direction="vertical" aria-label="本次可选工作表">{visible.map((sheet) => <Checkbox key={sheet.name}
        aria-label={'选择解析 ' + sheet.name} checked={selected.includes(sheet.name)}
        onChange={(event) => setSelected(event.target.checked
          ? [...selected, sheet.name] : selected.filter((name) => name !== sheet.name))}>
        {sheet.name}
      </Checkbox>)}</Space>
    </Space>
  </Modal>;
}
