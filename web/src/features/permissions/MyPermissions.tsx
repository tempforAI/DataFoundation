import { Alert, Button, Card, Empty, Input, List, Modal, Pagination, Select, Space, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { ACTION_LABELS, featureCatalog, permissions, selfExplain } from './types';
import type { DatasetPermission, SelfExplain } from './types';

type ExplainInput = components['schemas']['SelfExplainInput'];
const PAGE_SIZE = 30;
const CHANNELS = [
  { value: 'web', label: '页面' }, { value: 'sql', label: 'SQL 控制台' },
  { value: 'agent', label: '智能体' }, { value: 'dashboard', label: '面板' },
];

function safeValue(value: unknown): string {
  if (value === null) return '空';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '—';
}

export function MyPermissions(): ReactElement {
  const { me } = useSession();
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<DatasetPermission | null>(null);
  const [channel, setChannel] = useState('web');
  const [detail, setDetail] = useState<SelfExplain | null>(null);
  const [detailError, setDetailError] = useState<unknown>(null);
  const [detailBusy, setDetailBusy] = useState(false);
  const detailController = useRef<AbortController | null>(null);
  const result = useRequest<unknown>(`/me/permissions?limit=${PAGE_SIZE}&offset=${(page - 1) * PAGE_SIZE}&q=${encodeURIComponent(search)}`);
  const catalogResult = useRequest<unknown>('/permission-catalog');
  const data = permissions(result.data);
  const labels = new Map(featureCatalog(catalogResult.data).map((item) => [item.key, item.name]));
  useEffect(() => () => detailController.current?.abort(), []);

  async function explain(item: DatasetPermission, nextChannel: string): Promise<void> {
    detailController.current?.abort();
    const ctl = new AbortController();
    detailController.current = ctl;
    setSelected(item);
    setChannel(nextChannel);
    setDetail(null);
    setDetailError(null);
    setDetailBusy(true);
    const body: ExplainInput = { dataset: item.id, channel: nextChannel };
    try {
      const response = await request<unknown>('POST', '/me/permissions/explain', { body, signal: ctl.signal });
      if (!ctl.signal.aborted) setDetail(selfExplain(response));
    } catch (err) {
      if (!ctl.signal.aborted) setDetailError(err);
    } finally {
      if (!ctl.signal.aborted) setDetailBusy(false);
    }
  }
  function close(): void {
    detailController.current?.abort();
    setSelected(null);
    setDetail(null);
  }

  return <Space direction="vertical" size={16} style={{ width: '100%' }}>
    <Typography.Title level={2}>我的权限</Typography.Title>
    <Typography.Paragraph type="secondary">这里仅显示当前用户的功能点、属性及可发现资源，不显示隐藏字段或其数量。</Typography.Paragraph>
    <Card title="功能点">
      {me.features.length === 0 ? <Empty description="没有功能点，请联系管理员" /> :
        <Space wrap>{me.features.map((feature) => <Tag key={feature} title={feature}>{labels.get(feature) ?? feature}</Tag>)}</Space>}
    </Card>
    <Card title="我的用户属性">
      {result.error !== null && <RequestError error={result.error} retry={result.retry} />}
      {result.error === null && <Loading busy={result.busy}>
        <List dataSource={data.attributes} locale={{ emptyText: '没有用户属性' }} renderItem={(item) =>
          <List.Item><Space wrap><Typography.Text strong>{item.label || item.key}</Typography.Text>
            {item.values.map((value, i) => <Tag key={i}>{safeValue(value)}</Tag>)}</Space></List.Item>} />
      </Loading>}
    </Card>
    <Card title="可发现的数据集" extra={<Input.Search aria-label="搜索数据集" allowClear placeholder="逻辑名"
      onSearch={(value) => { setSearch(value.trim()); setPage(1); }} />}>
      {result.error !== null && <RequestError error={result.error} retry={result.retry} />}
      {result.error === null && <Loading busy={result.busy}>
        <List dataSource={data.datasets.items} locale={{ emptyText: '没有可发现的数据集' }} renderItem={(item) =>
          <List.Item actions={[<Button key="detail" type="link" disabled={!item.actions.includes('query')}
            onClick={() => { void explain(item, 'web'); }}>查看行列权限</Button>]}>
            <Space direction="vertical"><Link to={'/datasets/' + encodeURIComponent(item.id)}>{item.full_name}</Link>
              <Space wrap>{item.actions.map((action) => <Tag key={action}>{ACTION_LABELS[action] ?? action}</Tag>)}</Space></Space>
          </List.Item>} />
        <Pagination current={page} pageSize={PAGE_SIZE} total={data.datasets.total} showSizeChanger={false} onChange={setPage} />
      </Loading>}
    </Card>
    <Modal open={selected !== null} onCancel={close} footer={<Button onClick={close}>关闭</Button>} title={selected?.full_name ?? '行列权限'}>
      <Space direction="vertical" style={{ width: '100%' }}>
        <Select aria-label="渠道" value={channel} options={CHANNELS} onChange={(value) => { if (selected) void explain(selected, value); }} />
        <Alert type="info" message="仅显示此渠道下当前用户可见或脱敏列。" showIcon />
        {detailError !== null && <RequestError error={detailError} />}
        <Loading busy={detailBusy}>
          {detail && <><Typography.Text>{detail.rows_text}</Typography.Text>
            <List dataSource={detail.columns} renderItem={(column) => <List.Item><Typography.Text>{column.name}</Typography.Text>
              <Tag color={column.rule === 'mask' ? 'orange' : 'green'}>{column.rule === 'mask' ? '脱敏' : '可见'}</Tag></List.Item>} /></>}
        </Loading>
      </Space>
    </Modal>
  </Space>;
}
