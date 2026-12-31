import { Button, Empty, Input, Select, Space, Table, Typography } from 'antd';
import type { ReactElement } from 'react';
import { Link, useSearchParams } from 'react-router';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { StatusLines } from './StatusLines';
import type { Source, Sources as SourcesResult } from './types';
import { TYPE_NAMES } from './types';

const CONNECTIVITY_FAILURE_LABELS = new Map<string, string>([
  ['dns_failed', '主机名解析失败'],
  ['egress_blocked', '连接被阻止'],
  ['connect_timeout', '连接超时'],
  ['connect_refused', '连接被拒绝'],
  ['tls_failed', 'TLS 连接失败'],
  ['auth_failed', '认证失败'],
  ['database_not_found', '数据库或路径不存在'],
  ['permission_denied', '权限不足'],
  ['protocol_error', '协议错误'],
  ['upstream_error', '上游错误'],
  ['timeout', '测试超时'],
]);

function connectivityFailureLabel(connectivity: Source['connectivity']): string | null {
  if (connectivity.status !== 'failed') return null;
  const label = CONNECTIVITY_FAILURE_LABELS.get(connectivity.category) ?? '连通失败（未分类）';
  return connectivity.needs_retest ? '上次测试：' + label : label;
}

export function Sources(): ReactElement {
  const { me } = useSession();
  const [params, setParams] = useSearchParams();
  const q = params.get('q') ?? '';
  const type = params.get('type') ?? '';
  const lifecycle = params.get('lifecycle') ?? '';
  const connectivityValue = params.get('connectivity') ?? '';
  const connectivity = ['unknown', 'ok', 'failed'].includes(connectivityValue) ? connectivityValue : '';
  const size = [20, 50, 100].includes(Number(params.get('limit'))) ? Number(params.get('limit')) : 20;
  const offset = Math.max(0, Math.min(100000, Number(params.get('offset')) || 0));
  const query = new URLSearchParams({ limit: String(size), offset: String(offset), sort: params.get('sort') === '-updated_at' ? '-updated_at' : 'name' });
  if (q) query.set('q', q);
  if (type) query.set('type', type);
  if (lifecycle) query.set('lifecycle', lifecycle);
  if (connectivity) query.set('connectivity', connectivity);
  const result = useRequest<SourcesResult>('/sources?' + query.toString());
  const hasFilters = Boolean(q || type || lifecycle || connectivity);
  const emptyResult = !result.busy && result.error === null && result.data !== null &&
    Array.isArray(result.data.items) && result.data.items.length === 0 &&
    Number.isSafeInteger(result.data.total) && result.data.total >= 0 ? result.data : null;
  let emptyDescription = '暂无可显示的数据源';
  if (result.busy) emptyDescription = '正在读取数据源';
  else if (result.error !== null) emptyDescription = '未取得数据源列表';
  else if (emptyResult !== null) emptyDescription = emptyResult.total > 0
    ? '当前页没有数据源' : hasFilters ? '没有符合条件的数据源' : '还没有数据源，或你无权查看';
  function filter(key: string, value: string): void {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value); else next.delete(key);
    next.delete('offset'); setParams(next);
  }
  function clearFilters(): void {
    const next = new URLSearchParams(params);
    for (const key of ['q', 'type', 'lifecycle', 'connectivity', 'offset']) next.delete(key);
    setParams(next);
  }
  return <Space direction="vertical" size={16} style={{ width: '100%' }}>
    <Space style={{ justifyContent: 'space-between', width: '100%' }}>
      <Typography.Title level={2} style={{ margin: 0 }}>数据源</Typography.Title>
      <Link to="/sources/new"><Button type="primary">新建数据源</Button></Link>
    </Space>
    <Typography.Text type="secondary">只展示当前账号可以发现的数据源。启用、连通与发现状态分别记录。</Typography.Text>
    <Space wrap>
      <Input.Search key={q} aria-label="搜索数据源" placeholder="名称或源键" defaultValue={q} allowClear onSearch={(value) => filter('q', value)} />
      <Select aria-label="源类型" value={type} onChange={(value) => filter('type', value)} options={[{ value: '', label: '全部类型' }, ...Object.entries(TYPE_NAMES).map(([value,label]) => ({value,label}))]} style={{ width: 150 }} />
      <Select aria-label="启用状态" value={lifecycle} onChange={(value) => filter('lifecycle', value)} options={[{ value: '', label: '全部状态' },{ value: 'draft', label: '草稿' },{ value: 'enabled', label: '已启用' },{ value: 'disabled', label: '已停用' }]} style={{ width: 140 }} />
      <Select aria-label="连通状态" value={connectivity} onChange={(value) => filter('connectivity', value)} options={[{ value: '', label: '全部连通状态' }, { value: 'unknown', label: '未知' }, { value: 'ok', label: '已记录通过' }, { value: 'failed', label: '已记录失败' }]} style={{ width: 150 }} />
      {connectivity && <Button onClick={() => filter('connectivity', '')}>清除连通筛选</Button>}
      <Select aria-label="排序" value={query.get('sort')} onChange={(value) => filter('sort', value ?? 'name')} options={[{value:'name',label:'按名称'},{value:'-updated_at',label:'最近更新'}]} style={{width:130}} />
    </Space>
    {connectivity && <Typography.Text type="secondary">连通筛选依据已记录的状态，包含待重测历史结果，不代表当前探测。</Typography.Text>}
    {result.error !== null && <RequestError error={result.error} retry={result.retry} />}
    <Table<Source> loading={result.busy} dataSource={result.data?.items ?? []} rowKey="id"
      locale={{ emptyText: <Empty description={emptyDescription}>
        {emptyResult?.total === 0 && hasFilters && <Button onClick={clearFilters}>清除筛选</Button>}
        {emptyResult !== null && emptyResult.total > 0 && offset > 0 && <Button onClick={() => { const next = new URLSearchParams(params); next.delete('offset'); setParams(next); }}>返回第一页</Button>}
      </Empty> }}
      pagination={{ current: Math.floor(offset/size)+1, pageSize:size, total:result.data?.total ?? 0, showSizeChanger:true, pageSizeOptions:[20,50,100], onChange:(page,nextSize)=>{ const next=new URLSearchParams(params); next.set('limit',String(nextSize)); next.set('offset',String((page-1)*nextSize)); setParams(next); } }}
      columns={[
        { title:'名称', key:'name', render:(_,source)=>{
          const failure = connectivityFailureLabel(source.connectivity);
          return <div><Link to={'/sources/'+encodeURIComponent(source.id)}>{source.name}<br/><Typography.Text type="secondary">{source.key}</Typography.Text></Link>
            {failure !== null && <div><Typography.Text type={source.connectivity.needs_retest ? 'warning' : 'danger'}>{failure}</Typography.Text></div>}
          </div>;
        } },
        { title:'类型', key:'type', render:(_,source)=>TYPE_NAMES[source.type] ?? source.type },
        { title:'状态', key:'status', render:(_,source)=><StatusLines source={source}/> },
        { title:'负责人', key:'owner', render:(_,source)=>source.owner.name },
        { title:'最近测试', key:'checked', render:(_,source)=>source.connectivity.checked_at ? businessTime(source.connectivity.checked_at,me.timezone) : '—' },
      ]} />
  </Space>;
}
