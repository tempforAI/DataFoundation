import { Space, Tag } from 'antd';
import type { ReactElement } from 'react';
import type { Source } from './types';
import { LIFECYCLE_NAMES } from './types';

const DISCOVERY: Record<string, string> = { never: '未发现', running: '发现中', succeeded: '已发现', failed: '发现失败', stale: '结构过旧' };
export function StatusLines({ source }: { source: Source }): ReactElement {
  const connectivity = source.connectivity;
  const connected = connectivity.status === 'ok' && !connectivity.needs_retest;
  return <Space wrap size={4}>
    <Tag color={source.lifecycle === 'enabled' ? 'green' : 'default'}>启用：{LIFECYCLE_NAMES[source.lifecycle]}</Tag>
    <Tag color={connected ? 'green' : connectivity.status === 'failed' ? 'red' : 'gold'}>连通：{connectivity.needs_retest ? '待重测' : connectivity.status === 'ok' ? '通过' : connectivity.status === 'failed' ? '失败' : '未测试'}</Tag>
    <Tag color={source.discovery.status === 'succeeded' && !source.discovery.truncated ? 'green' : 'default'}>发现：{DISCOVERY[source.discovery.status] ?? '未知'}</Tag>
  </Space>;
}
