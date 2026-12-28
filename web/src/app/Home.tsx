import { Alert, Card, Col, List, Row, Space, Statistic, Tag, Typography } from 'antd';
import type { ReactElement } from 'react';
import { Link } from 'react-router';
import { useSession } from './session';
import { visiblePages } from './navigation';
import { useRequest } from '../shared/useRequest';
import type { Summary } from '../features/sources/types';
import { STATUS } from '../features/tasks/workModel';
import type { Jobs } from '../features/tasks/workModel';
import { Loading, RequestError } from '../shared/RequestState';

export function Home(): ReactElement {
  const { me } = useSession();
  const sources = useRequest<Summary>(me.features.includes('df.source.manage') ? '/sources/summary' : null);
  const recentJobs = useRequest<Jobs>('/jobs?mine=true&limit=10');
  const pages = visiblePages(me).filter((p) => p.path !== '/');
  return <Space direction="vertical" size={20} style={{ width: '100%' }}>
    <Typography.Title level={2}>首页概览</Typography.Title>
    {me.ai.provider === 'fake' && <Alert type="info" showIcon message="智能能力使用规则测试桩，不是真实模型。" />}
    {me.notices.some((notice) => notice.code === 'org_snapshot_stale') && <Alert type="warning" showIcon message="组织与权限信息过旧，请稍后重试。" />}
    <Row gutter={[16, 16]}>
      <Col xs={24} md={8}><Card><Statistic title="已授予功能" value={me.features.length} /></Card></Col>
      <Col xs={24} md={8}><Card><Statistic title="单次查询最大行数" value={me.limits.sql.max_rows} /></Card></Col>
      <Col xs={24} md={8}><Card><Typography.Text type="secondary">后台执行器</Typography.Text><Typography.Title level={4}>{me.deployment.worker ? '在线' : '未连接'}</Typography.Title></Card></Col>
    </Row>
    {me.features.includes('df.source.manage') && <Card title="数据源">
      {sources.data ? <Space wrap><Statistic title="已启用" value={sources.data.by_lifecycle.enabled}/><Statistic title="草稿" value={sources.data.by_lifecycle.draft}/><Link to="/sources?connectivity=failed" aria-label="查看已记录连通失败的数据源（含待重测）"><Statistic title="连通失败" value={sources.data.connectivity_failed}/></Link><Link to="/sources">查看数据源</Link></Space> : <Typography.Text type="secondary">{sources.error!==null?'数据源概况暂不可用':'正在读取数据源概况'}</Typography.Text>}
    </Card>}
    <Card title="我的最近任务" extra={<Link to="/tasks">查看任务中心</Link>}>
      {recentJobs.error !== null ? <RequestError error={recentJobs.error} retry={recentJobs.retry} /> : <Loading busy={recentJobs.busy}>
        <List size="small" dataSource={recentJobs.data?.items ?? []} locale={{ emptyText: '暂无最近任务' }} renderItem={(job) => <List.Item key={job.id}>
          <Space wrap>
            <Typography.Text>{job.kind_label}</Typography.Text>
            <Tag>{STATUS[job.status]}</Tag>
          </Space>
        </List.Item>} />
      </Loading>}
    </Card>
    <Card title="快捷入口">
      <Space wrap>{pages.map((page) => <Link key={page.path} to={page.path}>{page.title}</Link>)}</Space>
      {me.features.length === 0 && <Typography.Paragraph>你还没有任何数据基座功能，请联系管理员。</Typography.Paragraph>}
    </Card>
  </Space>;
}
