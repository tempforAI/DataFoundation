import { Alert, Button, Card, Checkbox, Input, List, Modal, Space, Tag, Typography } from 'antd';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useParams } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { landingPlan, parsedSheet } from './fileLanding';
import type { Source } from './types';

type FileVersionResult = components['schemas']['FileVersionResponse'];
type Choice = components['schemas']['SheetChoice'];
type Receipt = { id: string | null };
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const nonempty = (value: unknown): value is string => typeof value === 'string' && value.trim() !== '';

export function FileVersion(): ReactElement {
  const { id = '' } = useParams();
  const { me } = useSession();
  const scope = JSON.stringify([id, me.tenant?.id ?? '', me.user?.id ?? '',
    me.deployment.tier, me.deployment.worker, me.features.includes('df.source.manage')]);
  return <FileVersionScope key={scope} id={id} />;
}

function FileVersionScope({ id }: { id: string }): ReactElement {
  const { me } = useSession();
  const result = useRequest<FileVersionResult>('/file-versions/' + encodeURIComponent(id));
  const response = result.data;
  const file = response && UUID.test(id) && typeof response.id === 'string' && UUID.test(response.id) &&
    response.id.toLowerCase() === id.toLowerCase() ? response : null;
  const sourceId = file && typeof file.source_id === 'string' && UUID.test(file.source_id) ? file.source_id : undefined;
  const source = useRequest<Source>(sourceId ? '/sources/' + encodeURIComponent(sourceId) : null);
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<Choice[] | null>(null);
  const [waiting, setWaiting] = useState<{ previous: FileVersionResult | null } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const alive = useRef(false);
  const submitting = useRef(false);
  useLayoutEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const refreshing = waiting !== null && result.data === waiting.previous && result.error === null;
  const retryFile = result.retry;
  const retry = useCallback(() => {
    setPreview(null);
    // A retry keeps useRequest's old data. Freeze that response until a new response arrives.
    setWaiting({ previous: response });
    retryFile();
  }, [response, retryFile]);
  const status = file?.status;
  useEffect(() => {
    if (!status || !['uploaded', 'pending', 'parsing', 'landing'].includes(status)) return;
    const timer = window.setInterval(retry, 2000);
    return () => window.clearInterval(timer);
  }, [status, retry]);
  const hasIdentity = nonempty(me.tenant?.id) && nonempty(me.user?.id);
  const manages = Boolean(sourceId && source.data && source.data.id === sourceId
    && me.features.includes('df.source.manage') && source.data.my_actions?.includes('manage'));
  const supported = Boolean(file && file.status === 'ready' && file.original_deleted_at === null
    && (file.format === 'csv' || file.format === 'xlsx')
    && source.data?.type === 'file' && ['draft', 'enabled'].includes(source.data.lifecycle));
  const canWrite = hasIdentity && manages && supported && me.deployment.tier === 1
    && me.deployment.worker === true && !busy && receipt === null && !refreshing
    && !result.busy && result.error === null && !source.busy && source.error === null;
  const plan = file ? landingPlan(file, choices) : { sheets: [], error: null };
  const previewCurrent = preview !== null && canWrite && plan.error === null
    && JSON.stringify(preview) === JSON.stringify(plan.sheets);
  function change(next: Record<string, string>): void {
    setPreview(null);
    setChoices(next);
  }
  async function confirm(): Promise<void> {
    if (!previewCurrent || plan.sheets.length === 0 || submitting.current) return;
    submitting.current = true;
    setPreview(null);
    setBusy(true);
    setError(null);
    try {
      const job = await request<{ job_id?: unknown } | null>('POST',
        '/file-versions/' + encodeURIComponent(id) + '/land',
        { body: { sheets: plan.sheets, write_mode: 'replace' } });
      if (!alive.current) return;
      const jobId = job?.job_id;
      setReceipt({ id: typeof jobId === 'string' && UUID.test(jobId) ? jobId : null });
      retry();
    } catch (err) {
      if (alive.current) setError(err);
    } finally {
      submitting.current = false;
      if (alive.current) setBusy(false);
    }
  }
  return <Space direction="vertical" style={{ width: '100%' }}>
    {sourceId && <Link to={'/sources/' + encodeURIComponent(sourceId)}>返回数据源</Link>}
    <Typography.Title level={2}>文件解析与落地</Typography.Title>
    {response !== null && file === null && <Alert type="warning" message="文件版本与当前地址不一致，请刷新核对。"
      action={<Button onClick={retry}>刷新</Button>} />}
    {result.error !== null && <RequestError error={result.error} retry={retry} />}
    {error !== null && <RequestError error={error} />}
    {receipt !== null && <Alert type={receipt.id ? 'success' : 'warning'}
      message={receipt.id ? '已提交落地任务，请在任务中心核对执行结果。' : '提交回执缺少有效任务编号，请在任务中心核对，请勿重复提交。'}
      description={receipt.id ? '任务编号：' + receipt.id : undefined} />}
    <Loading busy={result.busy || refreshing}>{file && <>
      <Card title={file.file_name}><Space wrap><Tag>{file.status}</Tag>
        <Typography.Text>{file.format ?? '待识别'} · {file.size_bytes} 字节</Typography.Text>
        {file.format === 'csv' && typeof file.encoding === 'string' && file.encoding.trim() !== '' && <Typography.Text>编码：{file.encoding}</Typography.Text>}
        <Button disabled={busy} onClick={retry}>刷新</Button>
      </Space></Card>
      {file.error_code && <Alert type="warning" message={'解析未完成：' + file.error_code} />}
      <Card title="工作表结构"><List dataSource={file.sheets} renderItem={(sheet) => {
        const name = typeof sheet.name === 'string' ? sheet.name : '';
        if (!name) return null;
        const available = parsedSheet(sheet);
        const columns = Array.isArray(sheet.columns) ? sheet.columns : [];
        return <List.Item><Space direction="vertical" style={{ width: '100%' }}>
          <Space><Typography.Text strong>{name}</Typography.Text>{sheet.hidden === true && <Tag>隐藏工作表</Tag>}
            {typeof sheet.rows === 'number' && <Tag>{sheet.rows} 行</Tag>}
            {typeof sheet.cols === 'number' && Number.isSafeInteger(sheet.cols) && sheet.cols >= 0 && <Tag>{sheet.cols} 列</Tag>}</Space>
          <Space wrap>{columns.flatMap((col: unknown) => {
            if (typeof col !== 'object' || col === null || !('name' in col) || typeof col.name !== 'string') return [];
            const logicalType = 'logical_type' in col && typeof col.logical_type === 'string' && col.logical_type
              ? col.logical_type : 'type' in col && typeof col.type === 'string' ? col.type : '';
            return [<Tag key={col.name}>{col.name}{logicalType && ' · ' + logicalType}</Tag>];
          })}</Space>
          {manages && file.status === 'ready' && available && <Space>
            <Checkbox checked={Object.hasOwn(choices, name)} disabled={!canWrite} onChange={(event) => change(event.target.checked
              ? { ...choices, [name]: '' } : Object.fromEntries(Object.entries(choices).filter(([key]) => key !== name)))}>选择落地</Checkbox>
            {Object.hasOwn(choices, name) && <Input aria-label={'逻辑表名 ' + name} value={choices[name]} disabled={!canWrite}
              placeholder="逻辑表名（例如 orders）" onChange={(event) => change({ ...choices, [name]: event.target.value })} />}
          </Space>}
        </Space></List.Item>;
      }} /></Card>
      {manages && file.status === 'ready' && <>
        {!canWrite && receipt === null && <Alert type="info" message="当前条件仅可查看。落地需要档位 1、可用工作进程、完整当前身份及本数据源管理权限，且原文件未删除。" />}
        {plan.error && <Alert type="warning" message={plan.error} />}
        {Object.keys(choices).length > 0 && <Button disabled={busy} onClick={() => change({})}>清除全部选择</Button>}
        <Button type="primary" disabled={!canWrite || plan.sheets.length === 0 || plan.error !== null}
          onClick={() => setPreview(plan.sheets)}>预览落地</Button>
      </>}
      {previewCurrent && <Modal open title="确认工作表落地" onCancel={() => setPreview(null)} footer={<Space>
        <Button onClick={retry}>刷新并重新核对</Button>
        <Button onClick={() => setPreview(null)}>返回</Button>
        <Button type="primary" disabled={!canWrite} loading={busy} onClick={() => { void confirm(); }}>确认提交</Button>
      </Space>}>
        <Alert type="info" message="仅提交以下完整清单；目标名已存在时将由服务端拒绝，不会覆盖已有数据。" />
        <ul aria-label="工作表落地映射">{preview.map((choice) => <li key={choice.name}>{choice.name} → {'raw.' + choice.table_name}</li>)}</ul>
      </Modal>}
    </>}</Loading>
  </Space>;
}
