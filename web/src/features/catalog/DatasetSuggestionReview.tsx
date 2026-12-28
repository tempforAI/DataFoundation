import { Alert, Button, Card, Checkbox, Input, List, Modal, Space, Tag, Typography } from 'antd';
import { useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import type { components } from '../../api/schema';
import { request } from '../../api/client';

type Suggestion = components['schemas']['SuggestionOut'];
interface Props {
  datasetId: string;
  items: Suggestion[];
  busy: boolean;
  page: number;
  onRefresh: () => void;
}
type Outcome = 'applied' | 'failed' | 'unknown';
interface ReportRow { item: Suggestion; outcome: Outcome; reason?: string }
interface Report { page: number; op: 'accept' | 'reject'; rows: ReportRow[] }
interface PageScope { datasetId: string; page: number; source: Suggestion[] }
interface Choice extends PageScope {
  rows: Suggestion[];
  op: 'accept' | 'reject';
  batch: boolean;
  edited: boolean;
  value: string;
}

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown> : null;
}
function text(value: unknown): string {
  if (value === null || value === undefined) return '—';
  return typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'
    ? String(value) : '（结构化值）';
}
const fieldLabel: Record<Suggestion['field'], string> = {
  label: '中文名', description: '说明', row_meaning: '每行含义', semantic_type: '业务类型', sensitivity: '敏感级',
};
function reasonFor(code: unknown): string | undefined {
  switch (code) {
    case 'validation_failed': return '建议值不符合当前字段要求。';
    case 'version_conflict': return '原建议依据已更新，请重新核对当前值。';
    case 'ai_suggestion_not_found': return '这条建议已不在当前可处理的列表中。';
    default: return undefined;
  }
}
function limit(item: Suggestion): number | null {
  if (typeof item.suggested_value !== 'string' ||
      (item.current_value !== null && typeof item.current_value !== 'string')) return null;
  if (item.field === 'label') return 50;
  if (item.field === 'description') return item.column_name === null ? 1000 : 500;
  return item.field === 'row_meaning' && item.column_name === null ? 60 : null;
}
function batchReport(rows: Suggestion[], value: unknown): ReportRow[] {
  const body = record(value);
  if (!body || !Array.isArray(body.applied) || !Array.isArray(body.failed)) {
    return rows.map(item => ({ item, outcome: 'unknown' }));
  }
  const ids = new Set(rows.map(item => item.id));
  const applied = body.applied;
  const failed = body.failed.map(record);
  const malformed = applied.some(id => typeof id !== 'string' || !ids.has(id)) ||
    failed.some(row => !row || typeof row.id !== 'string' || !ids.has(row.id) ||
      typeof row.code !== 'string');
  return rows.map(item => {
    if (malformed) return { item, outcome: 'unknown' };
    const successCount = applied.filter(id => id === item.id).length;
    const failureCount = failed.filter(row => row?.id === item.id).length;
    const outcome: Outcome = successCount === 1 && failureCount === 0 ? 'applied'
      : successCount === 0 && failureCount === 1 ? 'failed' : 'unknown';
    const reason = outcome === 'failed' ? reasonFor(failed.find(row => row?.id === item.id)?.code) : undefined;
    return reason ? { item, outcome, reason } : { item, outcome };
  });
}
function singleReport(item: Suggestion, op: Choice['op'], value: unknown): ReportRow[] {
  const body = record(value);
  const dataset = record(body?.dataset);
  const matches = body?.id === item.id && dataset?.id === item.dataset.id &&
    body?.status === (op === 'accept' ? 'accepted' : 'rejected') &&
    body?.field === item.field && body?.column_name === item.column_name;
  return [{ item, outcome: matches ? 'applied' : 'unknown' }];
}

/** Only the current returned page of ordinary text suggestions can be reviewed here. */
export function DatasetSuggestionReview({ datasetId, items, busy, page, onRefresh }: Props): ReactElement {
  const [selection, setSelection] = useState<(PageScope & { ids: string[] }) | null>(null);
  const [candidate, setActive] = useState<Choice | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [report, setReport] = useState<Report | null>(null);
  const [resolved, setResolved] = useState<Set<string>>(() => new Set());
  const inFlight = useRef(false);
  const alive = useRef(false);
  const latest = useRef({ datasetId, onRefresh });
  useLayoutEffect(() => { latest.current = { datasetId, onRefresh }; }, [datasetId, onRefresh]);
  useLayoutEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  function samePage(scope: PageScope): boolean {
    return scope.datasetId === datasetId && scope.page === page && scope.source === items;
  }

  const counts = new Map<string, number>();
  for (const item of items) counts.set(item.id, (counts.get(item.id) ?? 0) + 1);
  const current = items.filter(item => item.dataset.id === datasetId && item.status === 'pending');
  const eligible = current.filter(item => limit(item) !== null &&
    counts.get(item.id) === 1 && !resolved.has(item.id));
  const byId = new Map<string, Suggestion>(eligible.map(item => [item.id, item] as const));
  const unavailable = busy || submitting;
  const selected = selection && samePage(selection) ? selection.ids : [];
  const selectedRows = eligible.filter(item => selected.includes(item.id));
  const active = candidate && !busy && samePage(candidate) &&
    candidate.rows.every(item => byId.get(item.id) === item) ? candidate : null;
  const editLimit = active?.edited && active.rows[0] ? limit(active.rows[0]) : null;
  const invalidEdit = active?.edited === true &&
    (editLimit === null || Array.from(active.value).length > editLimit);
  function choose(rows: Suggestion[], op: Choice['op'], batch: boolean, edited = false): void {
    if (unavailable || inFlight.current || rows.length === 0 ||
        rows.some(item => byId.get(item.id) !== item)) return;
    setActive({ datasetId, page, source: items, rows, op, batch, edited,
      value: edited && typeof rows[0]?.suggested_value === 'string' ? rows[0].suggested_value : '' });
  }
  async function submit(): Promise<void> {
    if (!active || unavailable || inFlight.current || invalidEdit) return;
    const choice = active;
    inFlight.current = true;
    setSubmitting(true);
    let rows: ReportRow[];
    try {
      if (choice.batch) {
        const response = await request<unknown>('POST', '/catalog/suggestions/decide', {
          body: { decisions: choice.rows.map(item => ({ id: item.id, op: choice.op })) },
        });
        rows = batchReport(choice.rows, response);
      } else {
        const item = choice.rows[0];
        if (!item) throw new Error('No selected suggestion');
        const response = await request<unknown>('POST',
          '/catalog/suggestions/' + encodeURIComponent(item.id) + '/' + choice.op,
          choice.edited ? { body: { value: choice.value } } : {});
        rows = singleReport(item, choice.op, response);
      }
    } catch {
      rows = choice.rows.map(item => ({ item, outcome: 'unknown' }));
    } finally {
      inFlight.current = false;
    }
    if (!alive.current || latest.current.datasetId !== choice.datasetId) return;
    setReport({ page: choice.page, op: choice.op, rows });
    setResolved(previous => new Set([...previous,
      ...rows.filter(row => row.outcome === 'applied').map(row => row.item.id)]));
    setSelection(null);
    setActive(null);
    // Scope freezes the old page synchronously, including uncertain outcomes.
    latest.current.onRefresh();
    setSubmitting(false);
  }
  const title = active?.edited ? '确认修改后采纳'
    : active?.batch ? (active.op === 'accept' ? '确认采纳所选建议' : '确认驳回所选建议')
      : active?.op === 'accept' ? '确认采纳建议' : '确认驳回建议';

  return <Space direction="vertical" style={{ width: '100%' }}>
    <Alert type="info" message="仅审核本表本页已返回的普通文字建议；采纳前请人工确认。"
      description="结构化值、敏感级和业务类型不在此编辑或批量处理。服务器仍会核验当前授权与源版本。" />
    {report && <Card title="本次处理结果"><div role="status" aria-label="本次处理结果">
      <Typography.Paragraph>第 {report.page} 页提交；请以刷新后的待处理建议为准，不会自动重发。</Typography.Paragraph>
      <List dataSource={report.rows} renderItem={row => <List.Item key={row.item.id}>
        <Space direction="vertical">
          <Typography.Text>{row.item.dataset.name}{row.item.column_name ? ' · ' + row.item.column_name : ''} · {fieldLabel[row.item.field]} · {row.item.id}</Typography.Text>
          <Typography.Text>{row.outcome === 'applied' ? '成功'
            : row.outcome === 'failed' ? '未处理' : '结果未知'}</Typography.Text>
          <Typography.Text type="secondary">{row.outcome === 'applied'
            ? (report.op === 'accept' ? '已采纳本条建议。' : '已驳回本条建议。')
            : row.outcome === 'failed' ? (row.reason ?? '服务器未处理；请刷新核对后重新选择。')
              : '未获得明确结果；请刷新核对后手工处理，不会自动重发。'}</Typography.Text>
        </Space>
      </List.Item>} />
    </div></Card>}
    <Space>
      <Button disabled={unavailable || selectedRows.length === 0}
        onClick={() => choose(selectedRows, 'accept', true)}>采纳所选建议</Button>
      <Button disabled={unavailable || selectedRows.length === 0}
        onClick={() => choose(selectedRows, 'reject', true)}>驳回所选建议</Button>
      <Typography.Text>已选 {selectedRows.length} 条本页文字建议</Typography.Text>
    </Space>
    {busy && <Typography.Text type="secondary">正在刷新待处理建议，旧页暂不可操作。</Typography.Text>}
    <List dataSource={current} locale={{ emptyText: busy ? '正在刷新本表建议' : '本页没有待处理的编目建议' }}
      renderItem={(item, index) => <List.Item key={item.id + ':' + index}>
        <Space direction="vertical" style={{ width: '100%' }}>
          <Typography.Text strong>{item.dataset.name}{item.column_name ? ' · ' + item.column_name : ''}</Typography.Text>
          <Space><Tag>{fieldLabel[item.field]}</Tag><Tag>{item.source === 'rule' ? '规则' : '模型'}</Tag></Space>
          <Typography.Text>当前：{text(item.current_value)} · 建议：{text(item.suggested_value)}</Typography.Text>
          <Typography.Text type="secondary">{item.evidence}</Typography.Text>
          {byId.has(item.id) ? <Space wrap>
            <Checkbox aria-label={'选择建议 ' + item.id} disabled={unavailable}
              checked={selected.includes(item.id)} onChange={event => {
                if (unavailable || inFlight.current) return;
                const checked = event.target.checked;
                setSelection(previous => {
                  const ids = previous && samePage(previous) ? previous.ids : [];
                  const others = ids.filter(id => id !== item.id);
                  return { datasetId, page, source: items, ids: checked ? [...others, item.id] : others };
                });
              }}>选择</Checkbox>
            <Button disabled={unavailable} onClick={() => choose([item], 'accept', false, true)}>修改后采纳</Button>
            <Button disabled={unavailable} onClick={() => choose([item], 'accept', false)}>采纳原值</Button>
            <Button disabled={unavailable} onClick={() => choose([item], 'reject', false)}>驳回</Button>
          </Space> : <Typography.Text type="secondary">{resolved.has(item.id)
            ? '本次会话已确认处理，不重复提交。' : '此项不属于本页可编辑、可批量处理的普通文字建议。'}</Typography.Text>}
        </Space>
      </List.Item>} />
    {active && <Modal open title={title} okText="确认提交" cancelText="返回"
      confirmLoading={submitting} okButtonProps={{ disabled: unavailable || invalidEdit }}
      onCancel={() => { if (!inFlight.current) setActive(null); }}
      onOk={() => { void submit(); }}>
      <Typography.Paragraph>仅处理当前明确选中的 {active?.rows.length ?? 0} 条建议；不会自动处理其他建议。</Typography.Paragraph>
      {active?.edited && active.rows[0] && <>
        <Input.TextArea aria-label={'修改建议 ' + active.rows[0].id} value={active.value}
          disabled={submitting} status={invalidEdit ? 'error' : ''}
          onChange={event => setActive({ ...active, value: event.target.value })} />
        <Typography.Text type={invalidEdit ? 'danger' : 'secondary'}>
          {Array.from(active.value).length} / {editLimit} 码点
        </Typography.Text>
      </>}
      {active && <List size="small" dataSource={active.rows} renderItem={item =>
        <List.Item key={item.id}>{item.dataset.name} · {fieldLabel[item.field]} · {item.id}</List.Item>} />}
    </Modal>}
  </Space>;
}
