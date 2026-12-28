import { Button, Input, Layout, Menu, Space, Tag, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { Link, Outlet, useLocation, useNavigate } from 'react-router';
import { RequestError } from '../shared/RequestState';
import { visiblePages } from './navigation';
import { useWorkCounts } from '../features/tasks/useWorkCounts';
import { SqlWorkspaceProvider } from '../features/sql/workspace';
import { SessionProvider, useSession } from './session';
import { mainLink } from './sessionUrl';

function Shell(): ReactElement {
  const { me, logout } = useSession();
  const location = useLocation();
  const navigate = useNavigate();
  const [error, setError] = useState<unknown>(null);
  const counts=useWorkCounts();
  const pages = visiblePages(me);
  const groups = [...new Set(pages.filter((p) => p.group !== '个人').map((p) => p.group))];
  const items = groups.map((g) => ({ type: 'group' as const, label: g, key: g, children: pages.filter((p) => p.group === g).map((p) => ({ key: p.path, label: p.title })) }));
  const selected = [...pages].reverse().find((p) => p.path === location.pathname || p.path !== '/' && location.pathname.startsWith(p.path + '/'))?.path;
  const main = mainLink(me.zens.web_url);
  return <Layout style={{ minHeight: '100vh' }}>
    <Layout.Header style={{ background: '#fff', display: 'flex', alignItems: 'center', justifyContent: 'space-between', paddingInline: 24 }}>
      <Space><Typography.Title level={4} style={{ margin: 0 }}>数据基座</Typography.Title>
        <Tag>{me.deployment.tier === 1 ? '连接版' : me.deployment.tier === 2 ? '留存版' : '企业版'}</Tag></Space>
      <Space wrap>
        {me.features.includes('df.catalog.view') && <Input.Search aria-label="全局搜索" placeholder="搜索数据集" onSearch={(q) => { void navigate('/catalog?q='+encodeURIComponent(q)); }} style={{width:180}}/>}
        <Typography.Text>{me.tenant.name} · {me.user.name}</Typography.Text>
        <Link to="/tasks">任务中心{counts.running!==null&&counts.running>0&&<Tag color="processing">{counts.running}</Tag>}</Link>
        <Link to="/notifications">通知中心{counts.unread!==null&&counts.unread>0&&<Tag color="blue">{counts.unread}</Tag>}</Link>
        <Link to="/me/permissions">我的权限</Link>
        {main && <a href={main} rel="noopener noreferrer" target="_blank">回到主程序</a>}
        <Button aria-label="退出数据基座" onClick={() => { void logout().catch(setError); }}>退出</Button>
      </Space>
    </Layout.Header>
    <Layout>
      <Layout.Sider width={224} theme="light" breakpoint="lg" collapsedWidth={0}>
        <Menu mode="inline" items={items} selectedKeys={selected ? [selected] : []} onClick={({ key }) => { void navigate(key); }} />
      </Layout.Sider>
      <Layout.Content style={{ padding: 24, minWidth: 0 }}>
        {error !== null && <RequestError error={error} />}
        <SqlWorkspaceProvider><Outlet key={me.tenant.id + ':' + me.user.id} /></SqlWorkspaceProvider>
      </Layout.Content>
    </Layout>
    <Layout.Footer style={{ textAlign: 'center' }}>时间按业务时区 {me.timezone} 显示 · {me.versions.app}</Layout.Footer>
  </Layout>;
}

export function App(): ReactElement {
  return <SessionProvider><Shell /></SessionProvider>;
}
