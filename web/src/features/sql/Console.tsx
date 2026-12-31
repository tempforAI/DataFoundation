import { Alert, Button, Card, Empty, Input, List, Pagination, Space, Tabs, Tag, Typography } from 'antd';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession, useUnsaved } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { takeDraft } from '../../shared/draftStore';
import { businessTime } from '../../shared/format';
import { permissions, selfExplain } from '../permissions/types';
import type { DatasetPermission, VisibleColumn } from '../permissions/types';
import { exportAllowed, newQueryId, restoreTabs, safeDownloadPath } from './model';
import { renderQueryResultPanel } from './QueryResultPanel';
import type { SqlTab, QueryResponse } from './model';
import { useSqlWorkspace } from './workspace';

type QueryInput = components['schemas']['QueryInput'];
type ExportRequest = components['schemas']['ExportRequest'];
type ExportResponse = components['schemas']['ExportResponse'];
type LinkResponse = components['schemas']['LinkResponse'];
type HistoryResponse = components['schemas']['HistoryResponse'];
type EngineWait = { startedAt: number; seconds: number };

function remainingEngineWait(wait: EngineWait | null): number {
  if (wait === null) return 0;
  const elapsedSeconds = Math.floor(Math.max(0, performance.now() - wait.startedAt) / 1000);
  return Math.max(0, wait.seconds - elapsedSeconds);
}

export function Console(): ReactElement {
  const { me } = useSession();
  const workspace = useSqlWorkspace();
  const [initial] = useState(() => {
    if (workspace) return workspace.ensure();
    const restored = restoreTabs(takeDraft(me.tenant.id, me.user.id, 'sql'));
    const tabs = restored.length ? restored : [{ id: '1', sql: '' }];
    return { tabs, active: tabs[0]?.id ?? '1', next: tabs.length + 1 };
  });
  const [tabs, setTabs] = useState<SqlTab[]>(initial.tabs);
  const [active, setActive] = useState(initial.active);
  const next = useRef(initial.next);
  const editor = useRef<HTMLTextAreaElement>(null);
  const controller = useRef<AbortController | null>(null);
  const runningId = useRef<string | null>(null);
  const pending = useRef(false);
  const engineWaitRef = useRef<EngineWait | null>(null);
  const [engineWait, setEngineWait] = useState<EngineWait | null>(null);
  const [retrySeconds, setRetrySeconds] = useState(0);
  const [busy, setBusy] = useState(false);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [cancelAccepted, setCancelAccepted] = useState(false);
  const [result, setResult] = useState<QueryResponse | null>(null);
  const [executedSql, setExecutedSql] = useState('');
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState('');
  const [resultPage, setResultPage] = useState(1);
  const [search, setSearch] = useState('');
  const [treePage, setTreePage] = useState(1);
  const [expanded, setExpanded] = useState<DatasetPermission | null>(null);
  const [columns, setColumns] = useState<VisibleColumn[]>([]);
  const [treeError, setTreeError] = useState<unknown>(null);
  const treeReq = useRef<AbortController | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [exported, setExported] = useState<ExportResponse | null>(null);
  const [exportError, setExportError] = useState<unknown>(null);
  const [exportBusy, setExportBusy] = useState(false);
  const tree = useRequest<unknown>(`/me/permissions?limit=50&offset=${(treePage - 1) * 50}&q=${encodeURIComponent(search)}`);
  const resources = permissions(tree.data).datasets;
  const history = useRequest<HistoryResponse>('/queries/history?limit=100');
  const sql = tabs.find((tab) => tab.id === active)?.sql ?? '';
  const workspaceFull = workspace !== null && tabs.length >= 10;

  useEffect(() => () => { controller.current?.abort(); treeReq.current?.abort(); }, []);
  useEffect(() => {
    if (engineWait === null) return;
    let timer: number | undefined;
    const update = (): void => {
      if (engineWaitRef.current !== engineWait) return;
      const remaining = remainingEngineWait(engineWait);
      setRetrySeconds(remaining);
      if (remaining > 0) {
        const elapsed = Math.max(0, performance.now() - engineWait.startedAt);
        timer = window.setTimeout(update, Math.max(1, 1000 - elapsed % 1000));
      } else {
        engineWaitRef.current = null;
        setEngineWait(null);
      }
    };
    const elapsed = Math.max(0, performance.now() - engineWait.startedAt);
    timer = window.setTimeout(update, Math.max(1, 1000 - elapsed % 1000));
    return () => { window.clearTimeout(timer); };
  }, [engineWait]);
  useEffect(() => { workspace?.save({ tabs, active, next: next.current }); }, [workspace, tabs, active]);
  const unsaved = useCallback(() => tabs.some((tab) => tab.sql.trim()) ? ({ editor: 'sql' as const, text: JSON.stringify(tabs.map((tab) => tab.sql)) }) : null, [tabs]);
  useUnsaved(unsaved);
  function setSql(value: string): void {
    setTabs((previous) => previous.map((tab) => tab.id === active ? { ...tab, sql: value } : tab));
  }
  function switchTab(id: string): void {
    if (pending.current) return;
    setActive(id); setResult(null); setExecutedSql(''); setError(null);
  }
  function newTab(value = ''): void {
    if (pending.current) return;
    if (tabs.length >= 10) { setNotice('最多可打开 10 个查询标签。'); return; }
    const id = String(next.current++);
    setTabs((previous) => [...previous, { id, sql: value }]);
    switchTab(id);
  }
  function closeTab(id: string): void {
    if (pending.current) return;
    if (tabs.length <= 1) { setSql(''); return; }
    const nextTabs = tabs.filter((tab) => tab.id !== id);
    setTabs(nextTabs);
    if (id === active) switchTab(nextTabs[0]?.id ?? '1');
  }
  function insert(value: string): void {
    if (pending.current) return;
    const start = editor.current?.selectionStart ?? sql.length;
    const end = editor.current?.selectionEnd ?? start;
    setSql(sql.slice(0, start) + value + sql.slice(end));
    editor.current?.focus();
  }
  async function expand(item: DatasetPermission): Promise<void> {
    treeReq.current?.abort();
    const ctl = new AbortController();
    treeReq.current = ctl;
    setExpanded(item);
    setColumns([]);
    setTreeError(null);
    if (!item.actions.includes('query')) return;
    try {
      const body: components['schemas']['SelfExplainInput'] = { dataset: item.id, channel: 'sql' };
      const raw = await request<unknown>('POST', '/me/permissions/explain', { body, signal: ctl.signal });
      if (!ctl.signal.aborted) setColumns(selfExplain(raw).columns);
    } catch (err) { if (!ctl.signal.aborted) setTreeError(err); }
  }

  async function execute(): Promise<void> {
    const selection = editor.current ? sql.slice(editor.current.selectionStart, editor.current.selectionEnd) : '';
    const statement = selection.trim() ? selection : sql;
    if (pending.current || remainingEngineWait(engineWaitRef.current) > 0 || !statement.trim()) return;
    const ctl = new AbortController();
    controller.current = ctl;
    const queryId = newQueryId();
    runningId.current = queryId;
    pending.current = true;
    setBusy(true); setCancelAccepted(false); setResult(null); setExecutedSql(''); setError(null); setNotice(''); setResultPage(1);
    let responseReceived = false;
    try {
      // Generated OpenAPI carries optional UUIDv4 for real in-flight cancel.
      const body: QueryInput = { sql: statement, context: 'console', query_id: queryId };
      const data = await request<QueryResponse>('POST', '/queries', { body, signal: ctl.signal });
      responseReceived = true;
      if (!ctl.signal.aborted) { setResult(data); setExecutedSql(statement); setNotice(''); history.retry(); }
    } catch (err) {
      if (!ctl.signal.aborted) {
        if (err instanceof ApiError && err.code === 'query_canceled') setNotice('查询已取消。');
        else {
          setError(err);
          if (!responseReceived && controller.current === ctl && runningId.current === queryId
            && err instanceof ApiError && err.status === 429 && err.code === 'engine_busy'
            && err.retryAfterSeconds !== null && Number.isSafeInteger(err.retryAfterSeconds) && err.retryAfterSeconds > 0) {
            const wait = { startedAt: performance.now(), seconds: err.retryAfterSeconds };
            engineWaitRef.current = wait;
            setEngineWait(wait);
            setRetrySeconds(wait.seconds);
          }
        }
      }
    } finally {
      if (controller.current === ctl) { pending.current = false; runningId.current = null; setBusy(false); setCancelAccepted(false); }
    }
  }
  async function cancelQuery(): Promise<void> {
    const id = runningId.current;
    const ctl = controller.current;
    if (!id || !ctl || cancelBusy || cancelAccepted) return;
    setCancelBusy(true);
    try {
      const path = '/queries/' + encodeURIComponent(id) + '/cancel';
      try { await request('POST', path); }
      catch (err) {
        // A request may not yet have reached the server's admission state.
        // Retry once only while the same original POST is still in flight.
        if (!(err instanceof ApiError && err.code === 'query_not_found') || runningId.current !== id || !pending.current) throw err;
        await new Promise<void>((resolve) => { window.setTimeout(resolve, 180); });
        if (runningId.current !== id || !pending.current) return;
        await request('POST', path);
      }
      if (controller.current === ctl && pending.current) {
        setCancelAccepted(true);
        setNotice('服务器已接受取消请求，等待查询结束。');
      }
      // Keep the original POST open until actual 409 query_canceled or a
      // completed response. A local abort alone is not the cancellation ack.
    } catch (err) {
      if (controller.current === ctl && pending.current) {
        setNotice('服务器未确认取消。查询可能继续运行，可选择停止本地等待。');
        if (!(err instanceof ApiError && err.code === 'query_not_found')) setError(err);
      }
    } finally { setCancelBusy(false); }
  }
  function stopWaiting(): void {
    // A local abort disconnects this request but is not a confirmed server
    // cancellation. Only the original server response confirms cancellation.
    controller.current?.abort();
    setNotice('已停止等待此请求。服务器尚未确认取消；查询可能继续运行。');
  }
  async function exportQuery(format: ExportRequest['format']): Promise<void> {
    if (!result || !executedSql || exportBusy) return;
    setExportBusy(true); setExportError(null);
    try {
      const body: ExportRequest = { kind: 'query', format, sql: executedSql };
      setExported(await request<ExportResponse>('POST', '/exports', { body }));
    } catch (err) { setExportError(err); }
    finally { setExportBusy(false); }
  }
  async function refreshExport(): Promise<void> {
    if (!exported || exportBusy) return;
    setExportBusy(true); setExportError(null);
    try { setExported(await request<ExportResponse>('GET', '/exports/' + encodeURIComponent(exported.id))); }
    catch (err) { setExportError(err); }
    finally { setExportBusy(false); }
  }
  async function download(): Promise<void> {
    if (!exported?.file_available || exportBusy) return;
    setExportBusy(true); setExportError(null);
    try {
      const link = await request<LinkResponse>('POST', '/exports/' + encodeURIComponent(exported.id) + '/download-link');
      const path = safeDownloadPath(link.url, exported.id);
      if (!path) throw new Error('无效下载链接');
      window.location.assign(path);
    } catch (err) { setExportError(err); }
    finally { setExportBusy(false); }
  }
  const canExport = result !== null && exportAllowed(result, new Map(resources.items.map((x) => [x.full_name, x.actions])), me.deployment.worker);

  return <Space direction="vertical" size={16} style={{ width: '100%' }}>
    <Typography.Title level={2}>SQL 控制台</Typography.Title>
    <Typography.Paragraph type="secondary">只允许查询（SELECT / WITH）。结果最多 {me.limits.sql.max_rows.toLocaleString()} 行，超时 {me.limits.sql.timeout_seconds} 秒；导出最多 {me.limits.export.max_rows.toLocaleString()} 行。</Typography.Paragraph>
    <div style={{ display: 'grid', gridTemplateColumns: 'minmax(200px, 250px) minmax(0, 1fr)', gap: 16 }}>
      <Card title="数据集" size="small">
        <Input.Search aria-label="查找数据集" allowClear placeholder="逻辑名" onSearch={(value) => { setSearch(value.trim()); setTreePage(1); }} />
        <Typography.Paragraph type="secondary">按当前用户权限列出资源；未提供元数据类型时不猜测。</Typography.Paragraph>
        {tree.error !== null && <RequestError error={tree.error} retry={tree.retry} />}
        {tree.error === null && <Loading busy={tree.busy}>
          <List dataSource={resources.items} locale={{ emptyText: '没有可发现的数据集' }} renderItem={(item) =>
            <List.Item><Space direction="vertical">
              <Button type="link" size="small" style={{ height: 'auto', whiteSpace: 'normal' }} onClick={() => { void expand(item); }}>{item.full_name}</Button>
              {item.actions.includes('query') ? <Button size="small" onClick={() => insert(item.full_name)} disabled={busy}>插入逻辑名</Button> : <Tag>无查询权限</Tag>}
            </Space></List.Item>} />
          <Pagination size="small" pageSize={50} current={treePage} total={resources.total} showSizeChanger={false} onChange={setTreePage} />
        </Loading>}
        {expanded && <><Typography.Text strong>{expanded.full_name}</Typography.Text>
          {treeError !== null && <RequestError error={treeError} />}
          <List size="small" dataSource={columns} locale={{ emptyText: '没有可显示的列' }} renderItem={(column) =>
            <List.Item><Button size="small" type="text" disabled={busy} onClick={() => insert(column.name)}>{column.name}</Button>
              {column.rule === 'mask' && <Tag color="orange">脱敏</Tag>}</List.Item>} /></>}
      </Card>
      <Space direction="vertical" style={{ width: '100%' }}>
        <Tabs type="editable-card" activeKey={active} onChange={switchTab} hideAdd={tabs.length >= 10}
          onEdit={(key, action) => { if (action === 'add') newTab(); else if (typeof key === 'string') closeTab(key); }}
          items={tabs.map((tab, index) => ({ key: tab.id, label: `查询 ${index + 1}`, closable: tabs.length > 1 }))} />
        <textarea ref={editor} aria-label="SQL" placeholder="请输入 SELECT 查询" value={sql}
          disabled={busy} onChange={(event) => setSql(event.target.value)} spellCheck={false}
          onKeyDown={(event) => { if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') { event.preventDefault(); void execute(); } }}
          style={{ width: '100%', minHeight: 180, fontFamily: 'monospace', padding: 12, resize: 'vertical' }} />
        <Space wrap>
          <Button type="primary" loading={busy} disabled={!sql.trim() || retrySeconds > 0} onClick={() => { void execute(); }}>运行</Button>
          <Button disabled={!busy || cancelBusy || cancelAccepted} loading={cancelBusy} onClick={() => { void cancelQuery(); }}>取消查询</Button>
          <Button disabled={!busy || cancelBusy} onClick={stopWaiting}>仅停止本地等待</Button>
          <Button onClick={() => { setShowHistory((value) => !value); history.retry(); }}>历史</Button>
          {canExport && <><Button disabled={exportBusy} onClick={() => { void exportQuery('csv'); }}>导出 CSV</Button>
            <Button disabled={exportBusy} onClick={() => { void exportQuery('xlsx'); }}>导出 Excel</Button></>}
        </Space>
        {(notice || workspaceFull) && <Alert type="info" message={notice || '最多可打开 10 个查询标签。'} showIcon />}
        {retrySeconds > 0 && <Alert type="warning" message={`操作太频繁,请 ${retrySeconds} 秒后再试`} showIcon />}
        {error !== null && <RequestError error={error} />}
        {showHistory && <Card title="我的最近查询" size="small">
          {history.error !== null && <RequestError error={history.error} retry={history.retry} />}
          <Loading busy={history.busy}><List dataSource={history.data?.items ?? []} locale={{ emptyText: '没有查询历史' }}
            renderItem={(entry) => <List.Item actions={[<Button key="copy" type="link" onClick={() => newTab(entry.sql_preview)}>将摘要放入新标签</Button>]}>
              <Space direction="vertical"><Typography.Text code>{entry.sql_preview}</Typography.Text>
                <Typography.Text type="secondary">{businessTime(entry.occurred_at, me.timezone, true)} · {entry.duration_ms} ms · {entry.status}</Typography.Text></Space>
            </List.Item>} /></Loading>
          <Typography.Text type="secondary">历史仅提供 SQL 前 200 字摘要，并非完整语句。请核对后再执行。</Typography.Text>
        </Card>}
        {busy && <Alert type="info" message="查询正在执行" showIcon />}
        {!busy && !result && error === null && <Empty description="运行查询后，结果将显示在这里" />}
        {result && renderQueryResultPanel({ result, timezone: me.timezone, page: resultPage, onPageChange: setResultPage, onNotice: setNotice,
          ...(canExport && !tree.busy && tree.error === null ? { exportMaxRows: me.limits.export.max_rows } : {}),
        })}
        {exportError !== null && <RequestError error={exportError} />}
        {exported && <Card size="small" title="导出任务"><Space wrap><Typography.Text>任务 {exported.id} · {exported.status}</Typography.Text>
          <Button onClick={() => { void refreshExport(); }} disabled={exportBusy}>刷新状态</Button>
          {exported.file_available && <Button type="primary" onClick={() => { void download(); }} disabled={exportBusy}>一次性下载</Button>}</Space></Card>}
      </Space>
    </div>
  </Space>;
}
