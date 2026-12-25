import { Alert, Button, Card, Checkbox, Form, Input, List, Modal, Pagination, Popconfirm, Select, Space, Table, Tag, Typography } from 'antd';
import { useCallback, useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useUnsaved } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { array, integer, object, text, validId } from '../permissions/types';

type AttributeInput = components['schemas']['AttributeInput'];
type AttributePatch = components['schemas']['AttributePatch'];
type ValuesInput = components['schemas']['ValuesInput'];
type AttributeRow = AttributeInput & { id: string };
const START = (): AttributeInput => ({ key: '', label: '', value_type: 'string', multi: false, source: 'manual', inherit_down: true, description: '' });
const SOURCES = [
  { value: 'manual', label: '手工' }, { value: 'import', label: '导入' },
  { value: 'dept_code', label: '部门编码' }, { value: 'dept_map', label: '部门映射' },
];
const TYPES = [
  { value: 'string', label: '文本' }, { value: 'number', label: '数字' },
  { value: 'date', label: '日期' }, { value: 'boolean', label: '布尔' },
];
function rows(value: unknown): { items: AttributeRow[]; total: number } {
  const raw = object(value);
  return { items: array(raw.items).map(object).map((item) => ({
    id: text(item.id), key: text(item.key), label: text(item.label), value_type: text(item.value_type),
    source: text(item.source), multi: item.multi === true, inherit_down: item.inherit_down === true,
    description: text(item.description),
    dept_map: item.dept_map === null ? null : Object.fromEntries(Object.entries(object(item.dept_map)).filter(([, v]) => Array.isArray(v))) as Record<string, unknown[]>,
  })).filter((item) => validId(item.id) && Boolean(item.key)), total: integer(raw.total) };
}
export function parseValues(raw: string, type: string, multi: boolean): unknown[] {
  if (raw.length > 50_000) throw new Error('属性值过长');
  const parsed: unknown = JSON.parse(raw);
  if (!Array.isArray(parsed) || parsed.length < 1 || parsed.length > 100 || (!multi && parsed.length !== 1)) throw new Error('属性值数量不合法');
  if (!parsed.every((v) => type === 'string' ? typeof v === 'string' :
    type === 'number' ? typeof v === 'number' && Number.isFinite(v) :
      type === 'boolean' ? typeof v === 'boolean' : type === 'date' && typeof v === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(v))) throw new Error('属性值类型不合法');
  return parsed as unknown[];
}
function safeValue(value: unknown): string {
  return typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean' ? String(value) : '—';
}
type MemberValue = { user_id: string; name: string; email: string; value_list: unknown[] };
function memberRows(raw: unknown): { items: MemberValue[]; total: number } {
  const data = object(raw);
  return { items: array(data.items).map(object).map((entry) => ({
    user_id: text(entry.user_id), name: text(entry.name), email: text(entry.email), value_list: array(entry.value_list),
  })).filter((entry) => validId(entry.user_id)), total: integer(data.total) };
}

function Values({ attribute }: { attribute: AttributeRow }): ReactElement {
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<MemberValue | null>(null);
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [validation, setValidation] = useState('');
  const list = useRequest<unknown>(`/user-attributes/${encodeURIComponent(attribute.id)}/values?limit=30&offset=${(page - 1) * 30}&q=${encodeURIComponent(query)}`);
  const data = memberRows(list.data);
  const unsaved = useCallback(() => selected ? ({ editor: 'form' as const }) : null, [selected]);
  useUnsaved(unsaved);
  async function save(): Promise<void> {
    if (!selected || busy || attribute.source !== 'manual') return;
    setValidation(''); setError(null);
    try {
      const body: ValuesInput = { value_list: parseValues(value, attribute.value_type, attribute.multi) };
      setBusy(true);
      await request('PUT', `/user-attributes/${encodeURIComponent(attribute.id)}/values/${encodeURIComponent(selected.user_id)}`, { body });
      setSelected(null); list.retry();
    } catch (err) { setError(err); }
    finally { setBusy(false); }
  }
  async function remove(item: MemberValue): Promise<void> {
    if (attribute.source !== 'manual') return;
    setError(null);
    try {
      await request('DELETE', `/user-attributes/${encodeURIComponent(attribute.id)}/values/${encodeURIComponent(item.user_id)}`);
      list.retry();
    } catch (err) { setError(err); }
  }
  return <Space direction="vertical" style={{ width: '100%' }}>
    <Input.Search aria-label="搜索成员" placeholder="姓名或邮箱" onSearch={(value) => { setQuery(value.trim()); setPage(1); }} />
    {attribute.source === 'import' && <Alert type="info" message="当前页面没有安全的先校验再确认导入流程，因此不提交 CSV 写入。" />}
    {list.error !== null && <RequestError error={list.error} retry={list.retry} />}
    {error !== null && <RequestError error={error} />}
    {validation && <Alert type="warning" message={validation} />}
    {list.error === null && <Loading busy={list.busy}>
      <List dataSource={data.items} renderItem={(item) => <List.Item actions={attribute.source === 'manual' ? [
        <Button key="edit" type="link" onClick={() => { setSelected(item); setValue(JSON.stringify(item.value_list)); }}>编辑</Button>,
        <Popconfirm key="delete" title="确认清除此成员的属性值？" onConfirm={() => { void remove(item); }}><Button type="link" danger>清除</Button></Popconfirm>,
      ] : []}>
        <Space direction="vertical"><Typography.Text>{item.name} · {item.email}</Typography.Text><Space wrap>{item.value_list.map((v, index) => <Tag key={index}>{safeValue(v)}</Tag>)}</Space></Space>
      </List.Item>} />
      <Pagination current={page} pageSize={30} total={data.total} showSizeChanger={false} onChange={setPage} />
    </Loading>}
    <Modal open={selected !== null} title="设置属性值" confirmLoading={busy} onCancel={() => { if (!busy) setSelected(null); }} onOk={() => { void save(); }}>
      <Typography.Paragraph>输入符合定义的 JSON 数组。不会保存到浏览器草稿。</Typography.Paragraph>
      <Input.TextArea aria-label="属性值 JSON" rows={4} value={value} onChange={(event) => { setValue(event.target.value); setValidation(''); }} />
    </Modal>
  </Space>;
}

export function Attributes(): ReactElement {
  const [page, setPage] = useState(1);
  const result = useRequest<unknown>(`/user-attributes?limit=30&offset=${(page - 1) * 30}`);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<AttributeRow | null>(null);
  const [draft, setDraft] = useState<AttributeInput>(START);
  const [dept, setDept] = useState('');
  const [selected, setSelected] = useState<AttributeRow | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [validation, setValidation] = useState('');
  const unsaved = useCallback(() => open ? ({ editor: 'form' as const }) : null, [open]);
  useUnsaved(unsaved);
  function begin(row?: AttributeRow): void {
    setSelected(null); setEditing(row ?? null); setDraft(row ?? START());
    setDept(row?.dept_map ? JSON.stringify(row.dept_map, null, 2) : '');
    setValidation(''); setError(null); setOpen(true);
  }
  function update(patch: Partial<AttributeInput>): void { setDraft((previous) => ({ ...previous, ...patch })); }
  async function save(): Promise<void> {
    if (busy) return;
    setValidation(''); setError(null);
    let mapping: Record<string, unknown[]> | null = null;
    try {
      if (!draft.key.trim() || !draft.label.trim()) throw new Error('请填写属性 key 与名称。');
      if (draft.source === 'dept_map') {
        const raw: unknown = JSON.parse(dept);
        if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) throw new Error('部门映射必须是 JSON 对象。');
        mapping = {};
        for (const [id, value] of Object.entries(object(raw))) {
          if (!validId(id)) throw new Error('部门 ID 必须为 UUID。');
          mapping[id] = parseValues(JSON.stringify(value), draft.value_type, draft.multi);
        }
      }
      setBusy(true);
      const body: AttributeInput = { key: draft.key, label: draft.label, value_type: draft.value_type,
        source: draft.source, multi: draft.source === 'dept_code' ? false : draft.multi,
        description: draft.description, inherit_down: draft.inherit_down, dept_map: mapping };
      if (editing) {
        const patch: AttributePatch = { label: body.label, description: body.description, inherit_down: body.inherit_down, dept_map: body.dept_map ?? null };
        await request('PATCH', '/user-attributes/' + encodeURIComponent(editing.id), { body: patch });
      } else await request('POST', '/user-attributes', { body });
      setOpen(false); result.retry();
    } catch (err) { setValidation(err instanceof Error ? err.message : '保存失败'); setError(err); }
    finally { setBusy(false); }
  }
  async function remove(row: AttributeRow): Promise<void> {
    setError(null);
    try { await request('DELETE', '/user-attributes/' + encodeURIComponent(row.id)); result.retry(); }
    catch (err) { setError(err); }
  }
  const data = rows(result.data);
  return <Space direction="vertical" size={16} style={{ width: '100%' }}>
    <Typography.Title level={2}>用户属性</Typography.Title>
    <Alert showIcon message="属性值及来源由服务端核验。不能修改会影响自身权限的属性；导入在安全预校验流程就绪前不可用。" />
    <Button type="primary" onClick={() => begin()}>新建属性</Button>
    {error !== null && <RequestError error={error} />}
    {result.error !== null && <RequestError error={result.error} retry={result.retry} />}
    {result.error === null && <Loading busy={result.busy}><Table rowKey="id" dataSource={data.items} pagination={false} columns={[
      { title: 'Key', dataIndex: 'key' }, { title: '名称', dataIndex: 'label' }, { title: '类型', dataIndex: 'value_type' },
      { title: '来源', render: (_: unknown, row: AttributeRow) => SOURCES.find((item) => item.value === row.source)?.label ?? row.source },
      { title: '单/多值', render: (_: unknown, row: AttributeRow) => row.multi ? '多值' : '单值' },
      { title: '操作', render: (_: unknown, row: AttributeRow) => <Space>
        <Button type="link" onClick={() => setSelected(row)}>查看取值</Button><Button type="link" onClick={() => begin(row)}>编辑</Button>
        <Popconfirm title="确认删除属性？已有授权引用时服务端会拒绝。" onConfirm={() => { void remove(row); }}><Button danger type="link">删除</Button></Popconfirm>
      </Space> },
    ]} /><Pagination current={page} pageSize={30} total={data.total} showSizeChanger={false} onChange={setPage} /></Loading>}
    {selected && <Card title={`属性取值：${selected.label}`} extra={<Button onClick={() => setSelected(null)}>关闭</Button>}><Values key={selected.id} attribute={selected} /></Card>}
    <Modal open={open} title={editing ? '编辑属性' : '新建属性'} onCancel={() => { if (!busy) setOpen(false); }} onOk={() => { void save(); }} confirmLoading={busy}>
      <Form layout="vertical">
        {validation && <Alert type="warning" message={validation} />}
        <Form.Item label="Key"><Input disabled={editing !== null} value={draft.key} onChange={(event) => update({ key: event.target.value })} /></Form.Item>
        <Form.Item label="名称"><Input value={draft.label} onChange={(event) => update({ label: event.target.value })} /></Form.Item>
        <Form.Item label="类型"><Select disabled={editing !== null || draft.source === 'dept_code'} options={TYPES} value={draft.value_type} onChange={(value) => update({ value_type: value })} /></Form.Item>
        <Form.Item label="来源"><Select disabled={editing !== null} options={SOURCES} value={draft.source} onChange={(value) => update({ source: value, ...(value === 'dept_code' ? { value_type: 'string', multi: false } : {}) })} /></Form.Item>
        <Form.Item><Checkbox disabled={editing !== null || draft.source === 'dept_code'} checked={draft.multi} onChange={(event) => update({ multi: event.target.checked })}>多值</Checkbox></Form.Item>
        {draft.source === 'dept_map' && <><Form.Item label="部门 UUID 到值数组的映射 JSON"><Input.TextArea rows={4} value={dept} onChange={(event) => setDept(event.target.value)} /></Form.Item>
          <Checkbox checked={draft.inherit_down} onChange={(event) => update({ inherit_down: event.target.checked })}>向下继承</Checkbox></>}
        <Form.Item label="说明"><Input.TextArea value={draft.description} onChange={(event) => update({ description: event.target.value })} /></Form.Item>
      </Form>
    </Modal>
  </Space>;
}
