import { Alert, Button, Card, Checkbox, Form, Input, Modal, Pagination, Popconfirm, Select, Space, Table, Tag, Typography } from 'antd';
import { useCallback, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, request } from '../../api/client';
import { errorMessage } from '../../api/errors';
import { useUnsaved } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { ACTION_LABELS, permissions, text, object, validId } from '../permissions/types';
import { applicableActions, CHANNELS, closeActions, grantRows, lockedAction, parseColumnRules, parseCondition, RESOURCES, roleFeatures, STATUS_LABELS, SUBJECTS } from './model';
import type { GrantInput, GrantRow } from './model';

const initial = (): GrantInput => ({ subject: { type: 'role', ref: '' }, resource: { type: 'dataset', ref: '' },
  actions: ['discover'], column_default: 'by_sensitivity', note: '', channels: null });
const PAGE_SIZE = 30;
function inlineError(error: unknown): ReactElement {
  const details = object(error instanceof ApiError ? error.details : null);
  return <Alert type="error" showIcon message={errorMessage(error)} description={error instanceof ApiError ?
    [error.code, error.requestId, text(details.exceeds)].filter(Boolean).join(' · ') : undefined} />;
}

export function Grants(): ReactElement {
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState('');
  const [subjectFilter, setSubjectFilter] = useState('');
  const [resourceFilter, setResourceFilter] = useState('');
  const filter = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String((page - 1) * PAGE_SIZE) });
  if (status) filter.set('status', status);
  if (subjectFilter) filter.set('subject_type', subjectFilter);
  if (resourceFilter) filter.set('resource_type', resourceFilter);
  const result = useRequest<unknown>('/grants?' + filter.toString());
  const rows = grantRows(result.data);
  const [datasetSearch, setDatasetSearch] = useState('');
  const datasetReq = useRequest<unknown>('/me/permissions?limit=100&q=' + encodeURIComponent(datasetSearch));
  const roleReq = useRequest<unknown>('/feature-grants');
  const datasets = permissions(datasetReq.data).datasets.items;
  const roles = roleFeatures(roleReq.data).filter((item) => !item.dangling);
  const [editing, setEditing] = useState<GrantRow | null>(null);
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<GrantInput>(initial);
  const [condition, setCondition] = useState('');
  const [columns, setColumns] = useState('');
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<unknown>(null);
  const [validation, setValidation] = useState('');
  const [notice, setNotice] = useState('');
  const unsaved = useCallback(() => open ? ({ editor: 'form' as const }) : null, [open]);
  useUnsaved(unsaved);

  function begin(row?: GrantRow): void {
    setEditing(row ?? null);
    const base = row ? { subject: row.subject, resource: row.resource, actions: closeActions(row.actions),
      column_default: row.column_default, note: row.note, channels: row.channels ?? null,
      valid_from: row.valid_from ?? null, valid_until: row.valid_until ?? null, version: row.version } : initial();
    setDraft(base);
    setCondition(row?.row_filter ? JSON.stringify(row.row_filter, null, 2) : '');
    setColumns(row?.column_rules ? JSON.stringify(row.column_rules, null, 2) : '');
    setDatasetSearch(''); setAck(false); setFailure(null); setValidation(''); setOpen(true);
  }
  function update(patch: Partial<GrantInput>): void { setDraft((previous) => ({ ...previous, ...patch })); setAck(false); }
  function subject(type: string): void { update({ subject: { type, ref: type === 'everyone' ? null : '' }, channels: null }); }
  function resource(type: string): void {
    update({ resource: { type, ref: type === 'all' ? null : '' }, actions: ['discover'], column_default: 'by_sensitivity' });
    setCondition(''); setColumns('');
  }
  function toggle(action: string, enabled: boolean): void {
    update({ actions: closeActions(enabled ? [...draft.actions, action] : draft.actions.filter((item) => item !== action)) });
  }
  const broad = draft.resource.type === 'all' || draft.actions.includes('write') || draft.column_default === 'visible';
  async function save(): Promise<void> {
    if (busy) return;
    setValidation(''); setFailure(null);
    try {
      if (!SUBJECTS.some((s) => s.value === draft.subject.type) || !RESOURCES.some((r) => r.value === draft.resource.type)) throw new Error('当前版本未支持修改此主体或资源类型。');
      if (draft.subject.type !== 'everyone' && !draft.subject.ref) throw new Error('请填写已知主体。');
      if (['member', 'department', 'department_tree', 'app'].includes(draft.subject.type) && !validId(draft.subject.ref ?? '')) throw new Error('主体必须是完整 UUID。');
      if (draft.resource.type !== 'all' && !draft.resource.ref) throw new Error('请填写已知资源。');
      if (!draft.actions.length) throw new Error('至少选择一个动作。');
      const parsed = parseCondition(condition);
      const rules = parseColumnRules(columns);
      if (parsed.value && (draft.resource.type !== 'dataset' || !draft.actions.includes('query'))) throw new Error('只有数据集查询授权可设置行过滤。');
      if (rules && draft.resource.type !== 'dataset') throw new Error('只有数据集授权可设置列规则。');
      if (draft.channels?.length === 0) throw new Error('至少选择一个渠道，或使用缺省渠道。');
      for (const date of [draft.valid_from, draft.valid_until]) {
        if (date && (!/(Z|[+-][0-9]{2}:[0-9]{2})$/.test(date) || !Number.isFinite(Date.parse(date)))) throw new Error('生效期须为包含时区的 ISO 日期时间。');
      }
      if (draft.valid_from && draft.valid_until && Date.parse(draft.valid_from) >= Date.parse(draft.valid_until)) throw new Error('结束时间必须晚于开始。');
      if (broad && !ack) throw new Error('请先确认授权范围。');
      const body: GrantInput = { ...draft, row_filter: parsed.value, column_rules: rules,
        ...(editing ? { version: editing.version } : {}) };
      setBusy(true);
      await request<unknown>(editing ? 'PUT' : 'POST', editing ? '/grants/' + encodeURIComponent(editing.id) : '/grants', { body });
      setOpen(false); setNotice('服务端已保存授权。'); result.retry();
    } catch (err) {
      if (err instanceof ApiError) setFailure(err);
      else setValidation(err instanceof Error ? err.message : '授权校验失败');
    } finally { setBusy(false); }
  }
  async function remove(row: GrantRow): Promise<void> {
    setFailure(null);
    try {
      await request('DELETE', '/grants/' + encodeURIComponent(row.id) + '?version=' + String(row.version));
      setNotice('服务端已删除授权。'); result.retry();
    } catch (err) { setFailure(err); }
  }
  let conditionSummary: string;
  try { const summary = parseCondition(condition); conditionSummary = `节点 ${summary.nodes}/50 · 深度 ${summary.depth}/6 · 随本体可见 ${summary.inherit}/2`; }
  catch { conditionSummary = '条件 JSON 尚未通过结构校验'; }
  return <Space direction="vertical" style={{ width: '100%' }} size={16}>
    <Typography.Title level={2}>授权</Typography.Title>
    <Alert type="info" message="管理权限不隐含查询或写入。授权的真实生效范围、元权限与冲突由服务端核验。" showIcon />
    <Space wrap>
      <Select aria-label="主体筛选" allowClear placeholder="主体类型" style={{ width: 160 }} options={SUBJECTS} onChange={(value) => { setSubjectFilter(value ?? ''); setPage(1); }} />
      <Select aria-label="资源筛选" allowClear placeholder="资源类型" style={{ width: 160 }} options={RESOURCES} onChange={(value) => { setResourceFilter(value ?? ''); setPage(1); }} />
      <Select aria-label="状态筛选" allowClear placeholder="状态" style={{ width: 140 }} options={Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label }))} onChange={(value) => { setStatus(value ?? ''); setPage(1); }} />
      <Button type="primary" onClick={() => begin()}>新建授权</Button>
    </Space>
    {notice && <Alert type="success" message={notice} />}
    {result.error !== null && <RequestError error={result.error} retry={result.retry} />}
    {failure !== null && !open && inlineError(failure)}
    {result.error === null && <Loading busy={result.busy}>
      <Table dataSource={rows.items} rowKey="id" pagination={false} scroll={{ x: 'max-content' }} columns={[
        { title: '主体', render: (_: unknown, row: GrantRow) => `${row.subject.type} ${row.subject.ref ?? '全员'}` },
        { title: '资源', render: (_: unknown, row: GrantRow) => `${row.resource.type} ${row.resource.ref ?? '全部'}` },
        { title: '动作', render: (_: unknown, row: GrantRow) => <Space wrap>{row.actions.map((item) => <Tag key={item}>{ACTION_LABELS[item] ?? item}</Tag>)}</Space> },
        { title: '状态', render: (_: unknown, row: GrantRow) => <Tag color={row.status === 'dangling' ? 'red' : 'default'}>{STATUS_LABELS[row.status] ?? row.status}</Tag> },
        { title: '版本', dataIndex: 'version' },
        { title: '操作', render: (_: unknown, row: GrantRow) => <Space><Button type="link" onClick={() => begin(row)}>编辑</Button>
          <Popconfirm title="删除授权将立即改变权限" onConfirm={() => { void remove(row); }}><Button type="link" danger>删除</Button></Popconfirm></Space> },
      ]} />
      <Pagination total={rows.total} current={page} pageSize={PAGE_SIZE} showSizeChanger={false} onChange={setPage} />
    </Loading>}
    <Modal open={open} title={editing ? '编辑授权' : '新建授权'} onCancel={() => { if (!busy) setOpen(false); }}
      onOk={() => { void save(); }} okText="保存" confirmLoading={busy} width={920}>
      <Form layout="vertical">
        {failure !== null && inlineError(failure)}
        {validation && <Alert type="warning" message={validation} showIcon />}
        <Card title="主体与资源" size="small">
          {roleReq.error !== null && <RequestError error={roleReq.error} retry={roleReq.retry} />}
          {datasetReq.error !== null && <RequestError error={datasetReq.error} retry={datasetReq.retry} />}
          <Form.Item label="主体类型"><Select value={draft.subject.type} options={SUBJECTS} onChange={subject} /></Form.Item>
          {draft.subject.type === 'role' ? <Form.Item label="角色"><Select aria-label="角色" options={roles.map((role) => ({ value: role.role_key, label: role.role_name }))} value={draft.subject.ref || null} onChange={(value) => update({ subject: { ...draft.subject, ref: value } })} /></Form.Item> :
            draft.subject.type !== 'everyone' && <Form.Item label="已知主体 ID" extra="组织选择接口未提供时，仅接受已知 UUID，由服务端核验。">
              <Input aria-label="主体 ID" value={draft.subject.ref ?? ''} onChange={(event) => update({ subject: { ...draft.subject, ref: event.target.value.trim() } })} /></Form.Item>}
          <Form.Item label="资源类型"><Select value={draft.resource.type} options={RESOURCES} onChange={resource} /></Form.Item>
          {draft.resource.type === 'dataset' ? <Form.Item label="数据集" extra="仅列可发现数据集；服务端再次核验。">
            <Select aria-label="数据集" showSearch filterOption={false} onSearch={setDatasetSearch} options={datasets.map((item) => ({ value: item.id, label: item.full_name }))} value={draft.resource.ref || null} onChange={(value) => update({ resource: { ...draft.resource, ref: value } })} /></Form.Item> :
            draft.resource.type !== 'all' && <Form.Item label="已知资源引用">
              <Input aria-label="资源引用" value={draft.resource.ref ?? ''} onChange={(event) => update({ resource: { ...draft.resource, ref: event.target.value.trim() } })} /></Form.Item>}
        </Card>
        <Card title="动作" size="small">
          <Space wrap>{applicableActions(draft.resource.type).map((action) => <Checkbox key={action} checked={draft.actions.includes(action)} disabled={lockedAction(action, draft.actions)}
            onChange={(event) => toggle(action, event.target.checked)}>{ACTION_LABELS[action] ?? action}</Checkbox>)}</Space>
          <Typography.Paragraph type="secondary">导出隐含查询及看目录；管理不含查询。</Typography.Paragraph>
        </Card>
        {draft.resource.type === 'dataset' && <Card size="small" title="行过滤与列规则">
          <Form.Item label={conditionSummary} extra="使用实际条件树 JSON；服务端核验列、类型、变量、元权限。">
            <Input.TextArea aria-label="行过滤 JSON" rows={5} value={condition} disabled={!draft.actions.includes('query')} onChange={(event) => setCondition(event.target.value)} placeholder='{"col":"region","op":"eq","value":"east"}' /></Form.Item>
          <Form.Item label="缺省列规则"><Select value={draft.column_default} options={[{ value: 'by_sensitivity', label: '按敏感级' }, { value: 'visible', label: '全部可见（高风险）' }]} onChange={(value) => update({ column_default: value })} /></Form.Item>
          <Form.Item label="列规则 JSON"><Input.TextArea aria-label="列规则 JSON" rows={3} value={columns} onChange={(event) => setColumns(event.target.value)} placeholder='{"phone":"mask"}' /></Form.Item>
        </Card>}
        <Card size="small" title="渠道、生效期和备注">
          <Form.Item label="渠道"><Select mode="multiple" options={CHANNELS} value={draft.channels ?? []}
            onChange={(values) => update({ channels: values.length ? values : null })} placeholder="缺省：成员渠道" /></Form.Item>
          <Form.Item label="开始时间（含时区 ISO，可空）"><Input value={draft.valid_from ?? ''} onChange={(event) => update({ valid_from: event.target.value || null })} /></Form.Item>
          <Form.Item label="结束时间（含时区 ISO，可空）"><Input value={draft.valid_until ?? ''} onChange={(event) => update({ valid_until: event.target.value || null })} /></Form.Item>
          <Form.Item label="备注"><Input.TextArea value={draft.note} maxLength={500} onChange={(event) => update({ note: event.target.value })} /></Form.Item>
        </Card>
        {broad && <><Alert type="warning" message="该授权范围可能涉及全部资源、写入或机密列。请核对影响范围。" /><Checkbox checked={ack} onChange={(event) => setAck(event.target.checked)}>我已核对拟授出的权限范围</Checkbox></>}
      </Form>
    </Modal>
  </Space>;
}
