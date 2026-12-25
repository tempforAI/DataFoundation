import { Descriptions, Typography } from 'antd';
import type { ReactElement } from 'react';
import { useSession } from './session';

export function Settings(): ReactElement {
  const { me } = useSession();
  return <>
    <Typography.Title level={2}>基本设置与限额</Typography.Title>
    <Typography.Paragraph type="secondary">以下为当前生效配置。此版本此页仅展示，不会修改部署或租户配置。</Typography.Paragraph>
    <Descriptions bordered column={1} items={[
      { key: 'tenant', label: '机构', children: me.tenant.name },
      { key: 'timezone', label: '业务时区', children: me.timezone },
      { key: 'tier', label: '档位', children: me.deployment.tier },
      { key: 'worker', label: '后台执行器', children: me.deployment.worker ? '在线' : '未连接' },
      { key: 'sql', label: 'SQL 查询限额', children: me.limits.sql.max_rows + ' 行 / ' + me.limits.sql.timeout_seconds + ' 秒' },
      { key: 'export', label: '导出限额', children: me.limits.export.max_rows + ' 行 / ' + me.limits.export.timeout_seconds + ' 秒' },
      { key: 'ai', label: '智能能力', children: !me.ai.enabled ? '未启用' : me.ai.provider === 'fake' ? '规则测试桩' : '已启用' },
    ]} />
  </>;
}
