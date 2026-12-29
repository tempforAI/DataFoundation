import { Result } from 'antd';
import { createBrowserRouter } from 'react-router';
import type { ReactElement, ReactNode } from 'react';
import { App } from './App';
import { Home } from './Home';
import { pageAccess, PAGES } from './navigation';
import { useSession } from './session';

function Guard({ path, children }: { path: string; children: ReactNode }): ReactElement {
  const { me } = useSession();
  const page = PAGES.find((item) => item.path === path);
  const access = page ? pageAccess(me, page) : 'notFound';
  if (access === 'tier') return <Result status="warning" title="当前部署未开通该功能" />;
  if (access === 'forbidden') return <Result status="403" title="你没有进入此页面的权限" subTitle={page?.feature} />;
  if (access !== 'allowed') return <Result status="404" title="找不到该对象，或你没有权限查看" />;
  return <>{children}</>;
}
function DatasetGuard({ children }: { children: ReactNode }): ReactElement {
  const { me } = useSession();
  if (!me.features.includes('df.catalog.view')) return <Result status="403" title="你没有查看数据目录的权限" />;
  return <>{children}</>;
}
export function createAppRouter(): ReturnType<typeof createBrowserRouter> {
  return createBrowserRouter([{ path: '/', element: <App />, children: [
    { index: true, element: <Home /> },
    { path: 'settings/general', lazy: async () => { const { Settings } = await import('./Settings'); return { Component: () => <Guard path="/settings/general"><Settings /></Guard> }; } },
    { path: 'settings/ai', lazy: async () => { const { AiSettings } = await import('../features/settings/AiSettings'); return { Component: () => <Guard path="/settings/ai"><AiSettings /></Guard> }; } },
    { path: 'settings/connection', lazy: async () => { const { ConnectionSettings } = await import('../features/settings/ConnectionSettings'); return { Component: () => <Guard path="/settings/connection"><ConnectionSettings /></Guard> }; } },
    { path: 'sources', lazy: async () => { const { Sources } = await import('../features/sources/Sources'); return { Component: () => <Guard path="/sources"><Sources /></Guard> }; } },
    { path: 'sources/new', lazy: async () => { const { SourceNew } = await import('../features/sources/SourceNew'); return { Component: () => <Guard path="/sources"><SourceNew /></Guard> }; } },
    { path: 'sources/:id', lazy: async () => { const { SourceDetail } = await import('../features/sources/SourceDetail'); return { Component: () => <Guard path="/sources"><SourceDetail /></Guard> }; } },
    { path: 'file-versions/:id', lazy: async () => { const { FileVersion } = await import('../features/sources/FileVersion'); return { Component: () => <Guard path="/sources"><FileVersion /></Guard> }; } },
    { path: 'catalog', lazy: async () => { const { Catalog } = await import('../features/catalog/Catalog'); return { Component: () => <Guard path="/catalog"><Catalog /></Guard> }; } },
    { path: 'catalog/suggestions', lazy: async () => { const { Suggestions } = await import('../features/catalog/Suggestions'); return { Component: () => <Guard path="/catalog/suggestions"><Suggestions /></Guard> }; } },
    { path: 'policy/grants', lazy: async () => { const { Grants } = await import('../features/policy/Grants'); return { Component: () => <Guard path="/policy/grants"><Grants /></Guard> }; } },
    { path: 'policy/features', lazy: async () => { const { Features } = await import('../features/policy/Features'); return { Component: () => <Guard path="/policy/features"><Features /></Guard> }; } },
    { path: 'policy/attributes', lazy: async () => { const { Attributes } = await import('../features/policy/Attributes'); return { Component: () => <Guard path="/policy/attributes"><Attributes /></Guard> }; } },
    { path: 'policy/explain', lazy: async () => { const { Explain } = await import('../features/policy/Explain'); return { Component: () => <Guard path="/policy/explain"><Explain /></Guard> }; } },
    { path: 'audit/access', lazy: async () => { const { AccessAudit } = await import('../features/audit/Audit'); return { Component: () => <Guard path="/audit/access"><AccessAudit /></Guard> }; } },
    { path: 'audit/operations', lazy: async () => { const { OperationsAudit } = await import('../features/audit/Audit'); return { Component: () => <Guard path="/audit/operations"><OperationsAudit /></Guard> }; } },
    { path: 'sql', lazy: async () => { const { Console } = await import('../features/sql/Console'); return { Component: () => <Guard path="/sql"><Console /></Guard> }; } },
    { path: 'actions', lazy: async () => { const { Actions } = await import('../features/actions/Actions'); return { Component: () => <Guard path="/actions"><Actions /></Guard> }; } },
    { path: 'actions/runs', lazy: async () => { const { ActionRuns } = await import('../features/actions/ActionRuns'); return { Component: ActionRuns }; } },
    { path: 'actions/:id', lazy: async () => { const { ActionDetail } = await import('../features/actions/Actions'); return { Component: ActionDetail }; } },
    { path: 'master-sync', lazy: async () => { const { MasterSync } = await import('../features/masterSync/MasterSync'); return { Component: () => <Guard path="/master-sync"><MasterSync /></Guard> }; } },
    { path: 'master-sync/:id', lazy: async () => { const { MasterSyncDetail } = await import('../features/masterSync/MasterSync'); return { Component: () => <Guard path="/master-sync"><MasterSyncDetail /></Guard> }; } },
    { path: 'tasks', lazy: async () => { const { Tasks } = await import('../features/tasks/Tasks'); return { Component: Tasks }; } },
    { path: 'notifications', lazy: async () => { const { Notifications } = await import('../features/notifications/Notifications'); return { Component: Notifications }; } },
    { path: 'me/permissions', lazy: async () => { const { MyPermissions } = await import('../features/permissions/MyPermissions'); return { Component: MyPermissions }; } },
    { path: 'datasets/:id', lazy: async () => { const { Dataset } = await import('../features/catalog/Dataset'); return { Component: () => <DatasetGuard><Dataset /></DatasetGuard> }; } },
    ...PAGES.filter((page) => !page.available).map((page) => ({ path: page.path.slice(1) + '/*', element: <Guard path={page.path}><></></Guard> })),
    { path: '*', element: <Result status="404" title="找不到该对象，或你没有权限查看" /> },
  ] }], { basename: '/app' });
}
