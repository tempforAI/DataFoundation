import { Alert, Button, Checkbox, List, Pagination, Space, Tag, Typography } from 'antd';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { useLocation, useNavigate, useSearchParams } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { WORK_CHANGED, safeWorkLink } from '../tasks/workModel';
import type { Notification, Notifications as Page } from '../tasks/workModel';

const LABEL: Record<string, string> = { schema_drift: '结构漂移', quality_alert: '质量告警', quality_recovered: '质量恢复', job_failed: '任务失败', subscription: '订阅', export_ready: '导出完成', system: '系统通知' };
type PageControls = {
  busy: boolean;
  beginWrite: () => boolean;
  finishWrite: () => void;
  isWriting: () => boolean;
  refresh: () => void;
};

export function Notifications(): ReactElement {
  const { me } = useSession();
  const identity = JSON.stringify([me.tenant?.id ?? null, me.user?.id ?? null]);
  return <NotificationSession key={identity} />;
}

function NotificationSession(): ReactElement {
  const location = useLocation();
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const writing = useRef(false);
  const refresh = useCallback(() => setRevision(value => value + 1), []);
  const beginWrite = useCallback(() => {
    if (writing.current) return false;
    writing.current = true;
    setBusy(true);
    return true;
  }, []);
  const finishWrite = useCallback(() => {
    writing.current = false;
    setBusy(false);
  }, []);
  const isWriting = useCallback(() => writing.current, []);
  const scope = JSON.stringify([location.key, location.pathname, location.search, revision]);
  return <NotificationPage key={scope} busy={busy} beginWrite={beginWrite} finishWrite={finishWrite} isWriting={isWriting} refresh={refresh} />;
}

function NotificationPage({ busy, beginWrite, finishWrite, isWriting, refresh }: PageControls): ReactElement {
  const { me } = useSession();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const unread = params.get('unread') === 'true';
  const requestedOffset = Number(params.get('offset') ?? '0');
  const offset = Number.isSafeInteger(requestedOffset) && requestedOffset >= 0 ? Math.min(99990, Math.floor(requestedOffset / 30) * 30) : 0;
  const page = offset / 30 + 1;
  const [selected, setSelected] = useState<string[]>([]);
  const [error, setError] = useState<unknown>(null);
  const alive = useRef(true);
  const result = useRequest<Page>(`/notifications?unread=${unread}&limit=30&offset=${offset}`);
  useLayoutEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  useEffect(() => {
    const timer = window.setInterval(() => { if (!isWriting()) refresh(); }, 60_000);
    return () => window.clearInterval(timer);
  }, [isWriting, refresh]);

  const data = result.data;
  const validPage = data !== null && Array.isArray(data.items) && Number.isSafeInteger(data.total) && data.total >= 0;
  const lastOffset = !result.busy && result.error === null && validPage && data.items.length === 0 && offset > 0 && offset >= data.total
    ? Math.floor(Math.max(0, data.total - 1) / 30) * 30
    : null;
  useEffect(() => {
    if (lastOffset === null) return;
    const next = new URLSearchParams(params);
    if (lastOffset) next.set('offset', String(lastOffset));
    else next.delete('offset');
    setParams(next, { replace: true });
  }, [lastOffset, params, setParams]);

  const ready = !result.busy && result.error === null && validPage && lastOffset === null;
  const selectedOnPage = ready && data !== null ? selected.filter(id => data.items.some(note => note.id === id && !note.read)) : [];
  async function read(body: components['schemas']['ReadInput'], after?: string | null): Promise<void> {
    if (!ready || !beginWrite()) return;
    setError(null);
    try {
      await request('POST', '/notifications/read', { body });
      if (!alive.current) return;
      setSelected([]);
      refresh();
      window.dispatchEvent(new Event(WORK_CHANGED));
      if (after) void navigate(after);
    } catch (err) {
      if (alive.current) setError(err);
    } finally {
      finishWrite();
    }
  }
  function open(note: Notification): void {
    if (!ready || busy || data === null || !data.items.some(item => item.id === note.id)) return;
    const link = safeWorkLink(note.link);
    if (!note.read) void read({ ids: [note.id] }, link);
    else if (link) void navigate(link);
  }
  function filterUnread(value: boolean): void {
    const next = new URLSearchParams(params);
    if (value) next.set('unread', 'true');
    else next.delete('unread');
    next.delete('offset');
    setSelected([]);
    setParams(next);
  }
  function changePage(value: number): void {
    const next = new URLSearchParams(params);
    const nextOffset = Number.isSafeInteger(value) && value > 0 ? Math.min(99990, (value - 1) * 30) : 0;
    if (nextOffset) next.set('offset', String(nextOffset));
    else next.delete('offset');
    setSelected([]);
    setParams(next);
  }
  return <Space direction="vertical" size={16} style={{ width: '100%' }}><Typography.Title level={2}>通知中心</Typography.Title>
    <Space wrap><Typography.Text>{!validPage ? '未读数暂不可用' : `未读 ${data.unread_count}`}</Typography.Text><Checkbox checked={unread} onChange={event => filterUnread(event.target.checked)}>只看未读</Checkbox><Button onClick={() => { void read({ all: true }); }} disabled={busy || !ready || data?.unread_count === 0}>全部已读</Button><Button onClick={() => { void read({ ids: selectedOnPage }); }} disabled={busy || !ready || selectedOnPage.length === 0}>选中标为已读</Button><Button onClick={refresh} disabled={busy}>刷新</Button></Space>
    {error !== null && <RequestError error={error} />}{result.error !== null ? <RequestError error={result.error} retry={refresh} /> : <Loading busy={result.busy || lastOffset !== null}>{data !== null && !validPage ? <Alert type="warning" message="本页通知信息未能核对，请刷新后再试。" /> : <><List dataSource={data?.items ?? []} locale={{ emptyText: '没有通知' }} renderItem={note => <List.Item actions={[<Button key="read" type="link" disabled={busy || !ready || note.read && !safeWorkLink(note.link)} onClick={() => open(note)}>{safeWorkLink(note.link) ? '查看对象' : '标为已读'}</Button>]}><Space align="start"><Checkbox aria-label={`选择通知 ${note.id}`} checked={selected.includes(note.id)} disabled={note.read || busy || !ready} onChange={event => { if (ready && !busy) setSelected(previous => event.target.checked ? [...previous, note.id] : previous.filter(value => value !== note.id)); }} /><Space direction="vertical"><Space><Tag color={note.read ? 'default' : 'blue'}>{note.read ? '已读' : '未读'}</Tag><Tag>{LABEL[note.kind] ?? '通知'}</Tag><Typography.Text strong={!note.read}>{note.title}</Typography.Text></Space><Typography.Paragraph style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', margin: 0 }}>{note.body}</Typography.Paragraph><Typography.Text type="secondary">{businessTime(note.created_at, me.timezone, true)}</Typography.Text></Space></Space></List.Item>} /><Pagination current={page} pageSize={30} total={data?.total ?? 0} showSizeChanger={false} onChange={changePage} /></>}</Loading>}
    {validPage && data.unread_count === 0 && <Alert type="info" message="当前没有未读通知。" />}
  </Space>;
}
