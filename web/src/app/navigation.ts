import type { Me } from './session';

export type Page = {
  path: string; title: string; group: string; feature?: string; tier?: number; phase?: string; available: boolean;
};

// Only pages backed by a real API and implemented in this candidate are shown.
// The full contractual route matrix is known, but undelivered pages are not faked.
export const PAGES: readonly Page[] = [
  { path: '/', title: '首页概览', group: '概览', available: true },
  { path: '/sources', title: '数据源', group: '数据', feature: 'df.source.manage', available: true },
  { path: '/catalog', title: '数据目录', group: '数据', feature: 'df.catalog.view', available: true },
  { path: '/catalog/suggestions', title: '编目建议', group: '数据', feature: 'df.dataset.manage', available: true },
  { path: '/sql', title: 'SQL 控制台', group: '数据', feature: 'df.sql.use', available: true },
  { path: '/pipeline/syncs', title: '同步', group: '加工', feature: 'df.pipeline.manage', tier: 2, phase: 'pipeline', available: false },
  { path: '/metrics', title: '指标', group: '分析', tier: 2, phase: 'semantic', available: false },
  { path: '/ask', title: '问数', group: '分析', feature: 'df.ask.use', tier: 2, phase: 'ask', available: false },
  { path: '/actions', title: '动作', group: '写回与开放', feature: 'df.action.manage', available: true },
  { path: '/master-sync', title: '主数据同步', group: '写回与开放', feature: 'df.master_sync.manage', available: true },
  { path: '/data-apis', title: '数据接口', group: '写回与开放', feature: 'df.api.manage', tier: 2, phase: 'data_api', available: false },
  { path: '/policy/grants', title: '授权', group: '权限与审计', feature: 'df.policy.manage', available: true },
  { path: '/policy/features', title: '功能点授予', group: '权限与审计', feature: 'df.policy.manage', available: true },
  { path: '/policy/attributes', title: '用户属性', group: '权限与审计', feature: 'df.policy.manage', available: true },
  { path: '/policy/explain', title: '权限体检', group: '权限与审计', feature: 'df.audit.view', available: true },
  { path: '/audit/access', title: '访问审计', group: '权限与审计', feature: 'df.audit.view', available: true },
  { path: '/audit/operations', title: '操作审计', group: '权限与审计', feature: 'df.audit.view', available: true },
  { path: '/settings/general', title: '基本设置与限额', group: '设置', feature: 'df.settings.manage', available: true },
  { path: '/settings/ai', title: 'AI 设置与用量', group: '设置', feature: 'df.settings.manage', available: true },
  { path: '/settings/connection', title: '对接状态', group: '设置', feature: 'df.settings.manage', available: true },
  { path: '/me/permissions', title: '我的权限', group: '个人', available: true },
];
export type Access = 'allowed' | 'tier' | 'notFound' | 'forbidden';

export function pageAccess(me: Me, page: Page): Access {
  if (page.tier !== undefined && me.deployment.tier < page.tier) return 'tier';
  if (page.phase && !me.deployment.phase_features.includes(page.phase)) return 'notFound';
  if (!page.available) return 'notFound';
  if (page.feature && !me.features.includes(page.feature)) return 'forbidden';
  return 'allowed';
}

export function visiblePages(me: Me): Page[] {
  return PAGES.filter((page) => pageAccess(me, page) === 'allowed');
}
