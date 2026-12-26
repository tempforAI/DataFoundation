import { Alert, Button, Checkbox, Popconfirm, Space, Table, Typography } from 'antd';
import { useCallback, useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession, useUnsaved } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { featureCatalog } from '../permissions/types';
import { roleFeatures } from './model';
import type { RoleFeature } from './model';

type FeatureInput = components['schemas']['FeatureInput'];
const COMPAT = ['df.metric.certify', 'df.ask.curate'];

export function Features(): ReactElement {
  const { me } = useSession();
  const catalog = useRequest<unknown>('/permission-catalog');
  const result = useRequest<unknown>('/feature-grants');
  const roles = roleFeatures(result.data);
  const columns = featureCatalog(catalog.data);
  const [changes, setChanges] = useState<Record<string, string[]>>({});
  const [busy, setBusy] = useState('');
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState('');
  const unsaved = useCallback(() => Object.keys(changes).length > 0 ? ({ editor: 'form' as const }) : null, [changes]);
  useUnsaved(unsaved);
  const explicit = (feature: string): boolean => roles.some((role) => role.role_key !== 'owner' && role.features.includes(feature));

  function canEdit(role: RoleFeature, feature: string): boolean {
    // Built-in self role restrictions can be represented from /me. Custom
    // memberships are not enumerated in /me, so server remains authoritative.
    return role.editable && !role.dangling && role.role_key !== me.user.identity && me.features.includes(feature);
  }
  function toggle(role: RoleFeature, feature: string, checked: boolean): void {
    if (!canEdit(role, feature)) return;
    setChanges((previous) => {
      const next = new Set(previous[role.role_key] ?? role.features);
      if (checked) next.add(feature); else next.delete(feature);
      return { ...previous, [role.role_key]: [...next] };
    });
  }
  async function save(role: RoleFeature): Promise<void> {
    const features = changes[role.role_key];
    if (!features || busy || !role.editable || role.dangling || role.role_key === me.user.identity) return;
    setBusy(role.role_key); setError(null); setNotice('');
    try {
      const body: FeatureInput = { features };
      await request<unknown>('PUT', '/feature-grants/' + encodeURIComponent(role.role_key), { body });
      setChanges((previous) => Object.fromEntries(Object.entries(previous).filter(([key]) => key !== role.role_key)));
      setNotice('已保存该角色的功能点。'); result.retry();
    } catch (err) { setError(err); }
    finally { setBusy(''); }
  }
  return <Space direction="vertical" style={{ width: '100%' }}>
    <Typography.Title level={2}>功能点授予</Typography.Title>
    <Alert type="info" message="所有者隐含全部功能点，不可修改。没有的功能点不能授出，自己的角色不可修改；最终由服务端重新核验。" showIcon />
    {notice && <Alert type="success" message={notice} />}
    {error !== null && <RequestError error={error} />}
    {catalog.error !== null && <RequestError error={catalog.error} retry={catalog.retry} />}
    {result.error !== null && <RequestError error={result.error} retry={result.retry} />}
    {catalog.error === null && result.error === null && <Loading busy={catalog.busy || result.busy}>
      <Table size="small" rowKey="role_key" dataSource={roles} pagination={false} scroll={{ x: 'max-content' }}
        columns={[
          { title: '角色', fixed: 'left', width: 180, render: (_: unknown, role: RoleFeature) => <Space direction="vertical">
            <Typography.Text strong>{role.role_name}</Typography.Text><Typography.Text type="secondary">{role.member_count} 名成员</Typography.Text>
            {role.role_key === 'owner' && <Typography.Text>隐含全部</Typography.Text>}{role.dangling && <Typography.Text type="danger">已失效</Typography.Text>}
          </Space> },
          ...columns.map((feature) => ({ key: feature.key, title: <Space direction="vertical"><Typography.Text>{feature.name}</Typography.Text>
            {COMPAT.includes(feature.key) && <Typography.Text type="secondary">{explicit(feature.key) ? '已单独授出' : '由指标管理兼任'}</Typography.Text>}</Space>,
            render: (_: unknown, role: RoleFeature) => <Checkbox aria-label={`${role.role_name} ${feature.name}`} checked={(changes[role.role_key] ?? role.features).includes(feature.key)}
              disabled={!canEdit(role, feature.key) || Boolean(busy)} onChange={(event) => toggle(role, feature.key, event.target.checked)} /> })),
          { title: '保存', fixed: 'right', render: (_: unknown, role: RoleFeature) => {
            const changed = changes[role.role_key];
            const special = COMPAT.some((feature) => !explicit(feature) && changed?.includes(feature));
            const button = <Button disabled={!changed || Boolean(busy)} loading={busy === role.role_key}
              onClick={special ? undefined : () => { void save(role); }}>保存</Button>;
            return special ? <Popconfirm title="首次单独授出后，指标管理的兼任规则将变化。确认保存？" onConfirm={() => { void save(role); }}>{button}</Popconfirm> : button;
          } },
        ]} />
    </Loading>}
  </Space>;
}
