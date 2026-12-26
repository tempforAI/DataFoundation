import { ApiError } from './client';

const MESSAGES: Record<string, string> = {
  unauthorized: '登录已失效，请重新进入。',
  csrf_failed: '请求验证失败，请刷新页面后重试。',
  csrf_missing: '请求验证信息缺失，请刷新页面。',
  permission_denied: '你没有执行此操作的权限，请联系管理员。',
  tenant_suspended: '本机构已停用，请联系管理员。',
  org_snapshot_stale: '组织与权限信息暂不可用，请稍后重试。',
  zens_unavailable: '暂时连不上主程序，请稍后重试。',
  engine_unavailable: '查询引擎暂不可用，请稍后重试。',
  audit_unavailable: '审计暂不可用，本次操作未返回结果。',
  source_unreachable: '数据源暂不可达，请稍后重试。',
  validation_failed: '输入内容未通过校验，请检查后重试。',
  worker_required: '此操作需要可用的后台执行器，请联系部署人员。',
  rate_limited: '请求过于频繁，请稍后重试。',
  version_conflict: '对象已被修改，请重新载入后再编辑。',
  resource_limit: '操作超过资源限额，请缩小范围。',
  query_timeout: '查询超时，请缩小查询范围。',
};

export function errorMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return '请求未完成，请检查网络后重试。';
  if (error.status === 404 || error.code.endsWith('_not_found')) return '找不到该对象，或你没有权限查看。';
  return MESSAGES[error.code] ?? (error.status >= 500 ? '服务暂不可用，请稍后重试。' : '请求未完成，请检查输入及权限。');
}
