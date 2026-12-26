import { Alert, Button, Input, Modal, Space, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, request } from '../../api/client';
import type { components, paths } from '../../api/schema';
import { RequestError } from '../../shared/RequestState';

type Dataset = paths['/api/v1/datasets/{id}']['get']['responses'][200]['content']['application/json'];
type DeleteBody = components['schemas']['DatasetDeleteBody'];
type Basis = { id: string; name: string; body: DeleteBody };

const visibleKinds = new Set(['action', 'dataset', 'data_api', 'dashboard']);
function DependencyNotice({ details }: { details: unknown }): ReactElement {
  const names: string[] = [];
  let hidden = false;
  if (Array.isArray(details)) {
    for (const value of details) {
      if (typeof value === 'object' && value !== null &&
          typeof value.kind === 'string' && visibleKinds.has(value.kind) &&
          typeof value.id === 'string' && typeof value.name === 'string' && value.name) {
        names.push(value.name);
      } else hidden = true;
    }
  } else hidden = true;
  return <Alert showIcon type="warning" message="存在下游依赖，未移除登记"
    description={<Space direction="vertical">
      {Array.from(new Set(names)).map(name => <Typography.Text key={name}>{name}</Typography.Text>)}
      {(hidden || names.length === 0) && <Typography.Text>另有不可查看或尚未确认的依赖。</Typography.Text>}
      <Typography.Text>请先处理阻断依赖，再重新核对当前登记。不会自动级联移除。</Typography.Text>
    </Space>}/>;
}

/** A retire capability is not a general manage or data-delete right. */
export function DatasetRetire({ dataset, feature, disabled = false, onRetired, onRefresh }: {
  dataset: Dataset; feature: boolean; disabled?: boolean; onRetired: () => void; onRefresh: () => void;
}): ReactElement | null {
  const [basis, setBasis] = useState<Basis | null>(null);
  const [typed, setTyped] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const inFlight = useRef(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const canRetire = feature && dataset.my_actions.includes('retire') &&
    typeof dataset.policy_version === 'number' && dataset.kind === 'federated' &&
    dataset.origin === 'table' && dataset.storage === null;
  if (!canRetire) return null;
  const changed = basis !== null && (basis.id !== dataset.id || basis.name !== dataset.full_name ||
    basis.body.if_updated_at !== dataset.updated_at || basis.body.policy_version !== dataset.policy_version);
  const conflict = error instanceof ApiError && error.status === 409;
  const dependency = error instanceof ApiError && error.code === 'dataset_in_use';

  function open(): void {
    if (!canRetire || disabled || inFlight.current || typeof dataset.policy_version !== 'number') return;
    setTyped(''); setError(null);
    setBasis({ id: dataset.id, name: dataset.full_name, body: {
      confirm: true, if_updated_at: dataset.updated_at, policy_version: dataset.policy_version,
    } });
  }
  async function retire(): Promise<void> {
    if (!basis || !canRetire || disabled || changed || typed !== basis.name ||
        inFlight.current || error !== null) return;
    inFlight.current = true; setBusy(true);
    try {
      await request<undefined>('DELETE', '/datasets/' + encodeURIComponent(basis.id), { body: basis.body });
      if (mounted.current) { setBasis(null); onRetired(); }
    } catch (err) { if (mounted.current) setError(err); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  function close(): void { if (!inFlight.current) setBasis(null); }

  return <>
    <Button danger disabled={disabled || busy} onClick={open}>移除数据集登记</Button>
    <Modal title="确认移除数据集登记" open={basis !== null} onCancel={close}
      onOk={() => { void retire(); }} okText="确认移除登记" cancelText="返回"
      confirmLoading={busy} closable={!busy} maskClosable={!busy} keyboard={!busy}
      cancelButtonProps={{disabled: busy}}
      okButtonProps={{danger: true, disabled: !basis || typed !== basis.name || changed ||
        disabled || busy || error !== null}}>
      <Space direction="vertical" style={{width: '100%'}}>
        <Typography.Paragraph>
          仅移除本数据集的逻辑登记、专属授权和字段元数据，不删除源端表、文件、业务数据、快照或历史审计。
          重新登记不会继承旧授权；存在下游依赖时服务端会拒绝。
        </Typography.Paragraph>
        {basis && <label>请输入完整数据集名称 <Typography.Text strong>{basis.name}</Typography.Text>
          <Input aria-label="完整数据集名称" value={typed} autoComplete="off" disabled={busy}
            onChange={e => setTyped(e.target.value)}/></label>}
        {changed && <Alert showIcon type="warning" message="登记或权限已变化，请重新核对后打开确认窗口。"/>}
        {dependency && error instanceof ApiError && <DependencyNotice details={error.details}/>}
        {error !== null && !dependency && <RequestError error={error}/>}
        {(changed || conflict || error !== null) && <Button disabled={busy} onClick={() => {
          close(); onRefresh();
        }}>返回并刷新登记</Button>}
      </Space>
    </Modal>
  </>;
}
