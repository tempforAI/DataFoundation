import { Space, Tag } from 'antd';
import type { ReactElement } from 'react';
import type { Source } from './types';
import { LIFECYCLE_NAMES } from './types';

const DISCOVERY: Record<string, string> = { never: '未发现', running: '发现中', succeeded: '已发现', failed: '发现失败', stale: '结构过旧' };

function hasRecordedTime(value: unknown): boolean {
  if (typeof value !== 'string') return false;
  const parts = /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.exec(value);
  if (parts === null || parts[0] !== value) return false;
  const day = parts[1];
  const midnight = Date.parse(day + 'T00:00:00Z');
  return Number.isFinite(midnight) && Number.isFinite(Date.parse(value)) && new Date(midnight).toISOString().slice(0, 10) === day;
}

export function StatusLines({ source }: { source: Source }): ReactElement {
  const connectivity = source.connectivity;
  const currentVersion = source.config_version;
  const testedVersion = connectivity.config_version_tested;
  const validCurrentVersion = Number.isSafeInteger(currentVersion) && currentVersion > 0;
  const neverTested = validCurrentVersion && connectivity.status === 'unknown' && testedVersion === null &&
    connectivity.checked_at === null && connectivity.needs_retest === true;
  const previousStatus = connectivity.status === 'ok' ? '通过' : connectivity.status === 'failed' ? '失败' : null;
  const hasHistory = previousStatus !== null && connectivity.needs_retest === true && validCurrentVersion &&
    typeof testedVersion === 'number' && Number.isSafeInteger(testedVersion) && testedVersion > 0 &&
    testedVersion < currentVersion && hasRecordedTime(connectivity.checked_at);
  const connected = connectivity.status === 'ok' && !connectivity.needs_retest;
  return <Space wrap size={4}>
    <Tag color={source.lifecycle === 'enabled' ? 'green' : 'default'}>启用：{LIFECYCLE_NAMES[source.lifecycle]}</Tag>
    <Tag color={connected ? 'green' : connectivity.status === 'failed' ? 'red' : 'gold'}>连通：{neverTested ? '未测试' : connectivity.needs_retest ? '待重测' : connectivity.status === 'ok' ? '通过' : connectivity.status === 'failed' ? '失败' : '未测试'}</Tag>
    <Tag color={source.discovery.status === 'succeeded' && !source.discovery.truncated ? 'green' : 'default'}>发现：{DISCOVERY[source.discovery.status] ?? '未知'}</Tag>
    {hasHistory && <span>上次记录：{previousStatus}（配置版本 {testedVersion}）；当前版本 {currentVersion}。配置已改，需重新测试。</span>}
  </Space>;
}
