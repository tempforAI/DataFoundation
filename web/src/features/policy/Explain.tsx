import { Alert, Button, Card, Form, Input, List, Select, Space, Tag, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { ACTION_LABELS, array, object, permissions, text, validId } from '../permissions/types';
import { CHANNELS } from './model';

type ExplainInput = components['schemas']['ExplainInput'];
function stepLabel(check: string): string {
  const labels: Record<string, string> = { subject: '主体', versions: '版本', grants: '授权', action: '动作', rows: '行范围', inherit: '随本体可见', columns: '列规则' };
  return labels[check] ?? check;
}
export function Explain(): ReactElement {
  const datasets = useRequest<unknown>('/me/permissions?limit=100');
  const [subject, setSubject] = useState('');
  const [resource, setResource] = useState('');
  const [action, setAction] = useState('query');
  const [channel, setChannel] = useState('web');
  const [at, setAt] = useState('');
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Record<string, unknown> | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [validation, setValidation] = useState('');
  async function execute(): Promise<void> {
    if (busy) return;
    setValidation(''); setError(null); setResult(null);
    if (!validId(subject) || !resource.trim()) { setValidation('请填写已知成员 UUID 与资源。'); return; }
    if (at && (!/(Z|[+-]\d{2}:\d{2})$/.test(at) || !Number.isFinite(Date.parse(at)))) { setValidation('时刻须包含时区。'); return; }
    const body: ExplainInput = { subject: { type: 'member', id: subject }, resource: validId(resource) ?
      { type: 'dataset', id: resource } : { type: 'dataset', name: resource }, action, channel, at: at || null };
    setBusy(true);
    try { setResult(object(await request<unknown>('POST', '/policy/explain', { body }))); }
    catch (err) { setError(err); } finally { setBusy(false); }
  }
  return <Space direction="vertical" size={16} style={{ width: '100%' }}>
    <Typography.Title level={2}>权限体检</Typography.Title>
    <Alert message="体检仅依服务端已保存授权，在当前权限下完成，并写入操作审计。" showIcon />
    <Card><Form layout="vertical">
      <Form.Item label="成员 UUID" extra="组织主体选择接口暂未提供；输入已知的成员 ID，由服务端核验。"><Input value={subject} onChange={(event) => setSubject(event.target.value.trim())} /></Form.Item>
      <Form.Item label="数据集"><Select showSearch value={resource || null} options={permissions(datasets.data).datasets.items.map((item) => ({ value: item.id, label: item.full_name }))}
        onChange={(value: string) => setResource(value)} placeholder="选择可发现的数据集" /></Form.Item>
      <Form.Item label="或输入已知数据集逻辑名 / UUID"><Input value={resource} onChange={(event) => setResource(event.target.value.trim())} /></Form.Item>
      <Form.Item label="动作"><Select value={action} onChange={setAction} options={Object.entries(ACTION_LABELS).map(([value, label]) => ({ value, label }))} /></Form.Item>
      <Form.Item label="渠道"><Select value={channel} onChange={setChannel} options={CHANNELS} /></Form.Item>
      <Form.Item label="时刻（可空，ISO 包含时区）"><Input value={at} onChange={(event) => setAt(event.target.value)} /></Form.Item>
      {validation && <Alert type="warning" message={validation} />}
      <Button type="primary" loading={busy} onClick={() => { void execute(); }}>体检</Button>
    </Form></Card>
    {error !== null && <RequestError error={error} />}
    {result && <Card title={result.allowed === true ? '允许' : '不允许'}>
      <List dataSource={array(result.steps).map(object)} renderItem={(step) => <List.Item>
        <Space direction="vertical"><Space><Typography.Text strong>{stepLabel(text(step.check))}</Typography.Text>
          <Tag color={step.passed === true ? 'green' : 'red'}>{step.passed === true ? '通过' : '未通过'}</Tag></Space>
          {typeof step.detail === 'string' && <Typography.Text>{step.detail}</Typography.Text>}
          {typeof step.sql === 'string' && <Typography.Paragraph code>{step.sql}</Typography.Paragraph>}
          {array(step.grants).map(object).map((grant, i) => <Typography.Text key={i}>{text(grant.id)}</Typography.Text>)}
          {array(step.columns).map(object).map((column, i) => <Space key={i}><Typography.Text>{text(column.name)}</Typography.Text><Tag>{text(column.rule)}</Tag></Space>)}
        </Space></List.Item>} />
    </Card>}
  </Space>;
}
