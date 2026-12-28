import { Alert, Button, Card, Input, Space, Typography } from 'antd';
import { useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate } from 'react-router';
import { ApiError, uploadForm } from '../../api/client';
import { useSession } from '../../app/session';
import type { Source } from './types';

type Phase = 'idle' | 'pending' | 'uncertain' | 'rejected' | 'accepted';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const uuidText = (value: unknown): value is string => typeof value === 'string' && UUID.test(value);

function uploadReceipt(value: unknown): { file_version_id: string; job_id: string } | null {
  if (typeof value !== 'object' || value === null || !('file_version_id' in value) || !('job_id' in value)) return null;
  const { file_version_id, job_id } = value;
  return typeof file_version_id === 'string' && UUID.test(file_version_id)
    && typeof job_id === 'string' && UUID.test(job_id) ? { file_version_id, job_id } : null;
}

/** Kept mounted for this route and identity, including a temporary failed source GET. */
export function SourceFileUpload({ id, source, ready, busy, onBusy }: {
  id: string; source: Source | null; ready: boolean; busy: boolean; onBusy: (value: boolean) => void;
}): ReactElement | null {
  const { me } = useSession();
  const nav = useNavigate();
  const manages = source !== null && me.features.includes('df.source.manage')
    && source.my_actions?.includes('manage') === true;
  const allowed = Boolean(source && ready && manages && source.type === 'file'
    && UUID.test(id) && typeof source.id === 'string' && UUID.test(source.id)
    && source.id.toLowerCase() === id.toLowerCase()
    && ['draft', 'enabled'].includes(source.lifecycle)
    && uuidText(me.tenant?.id) && uuidText(me.user?.id)
    && me.deployment.tier === 1 && me.deployment.worker === true);
  const scope = JSON.stringify([id, me.tenant?.id ?? '', me.user?.id ?? '', source?.id ?? '',
    source?.type ?? '', source?.lifecycle ?? '',
    manages, me.deployment.tier, me.deployment.worker, ready]);
  const [file, setFile] = useState<File | null>(null);
  const [localError, setLocalError] = useState('');
  const [phase, setPhase] = useState<Phase>('idle');
  const [inputVersion, setInputVersion] = useState(0);
  const [draftScope, setDraftScope] = useState(scope);
  const alive = useRef(false);
  const currentScope = useRef(scope);
  const generation = useRef(0);
  const sending = useRef(false);
  useLayoutEffect(() => {
    if (currentScope.current !== scope) {
      currentScope.current = scope;
      generation.current += 1;
    }
  }, [scope]);
  useLayoutEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  // A capability transition also discards an unsubmitted selection. The outcome
  // of a prior submission is separate: an ordinary reread cannot unlock it.
  if (draftScope !== scope) {
    setDraftScope(scope);
    setFile(null);
    setLocalError('');
    setInputVersion((previous) => previous + 1);
  }

  async function upload(): Promise<void> {
    if (!allowed || !file || busy || phase !== 'idle' || sending.current) return;
    setLocalError('');
    const suffix = file.name.toLowerCase().split('.').at(-1);
    const max = suffix === 'csv' ? 100 * 1024 * 1024 : suffix === 'xlsx' ? 20 * 1024 * 1024 : 0;
    if (!max || file.size > max) {
      setLocalError('请选择符合大小限制的 CSV 或 XLSX 文件。');
      return;
    }
    const attempt = generation.current;
    const form = new FormData();
    form.set('file', file);
    form.set('options', '{}');
    sending.current = true;
    setPhase('pending');
    onBusy(true);
    try {
      const value = await uploadForm<unknown>('/sources/' + encodeURIComponent(id) + '/files', form);
      if (!alive.current) return;
      if (attempt !== generation.current || currentScope.current !== scope) {
        setPhase('uncertain');
        return;
      }
      const queued = uploadReceipt(value);
      if (queued === null) {
        setPhase('uncertain');
        return;
      }
      setFile(null);
      setInputVersion((previous) => previous + 1);
      setPhase('accepted');
      void nav('/file-versions/' + encodeURIComponent(queued.file_version_id));
    } catch (error) {
      if (!alive.current) return;
      if (attempt === generation.current && currentScope.current === scope
        && error instanceof ApiError && error.status === 413 && error.code === 'file_too_large') {
        setFile(null);
        setInputVersion((previous) => previous + 1);
        setPhase('rejected');
      } else setPhase('uncertain');
    } finally {
      sending.current = false;
      if (alive.current) onBusy(false);
    }
  }

  if (source?.type !== 'file' || !manages) return null;
  if (me.deployment.worker !== true) return <Card title="上传文件">
    <Alert type="warning" message="上传文件需要部署 df-worker，请联系部署人员。" />
  </Card>;
  const editable = allowed && !busy && (phase === 'idle' || phase === 'rejected');
  return <Card title="上传文件"><Space direction="vertical" style={{ width: '100%' }}>
    {!allowed && <Alert type="info" message="当前条件仅可查看。上传需要档位 1、可用工作进程、完整当前身份和本数据源管理权限，且文件源处于草稿或已启用状态。" />}
    <Typography.Paragraph>CSV ≤ 100 MiB；XLSX ≤ 20 MiB（服务端另行校验解压限制）。一次上传一个文件。</Typography.Paragraph>
    <Input key={inputVersion} type="file" accept=".csv,.xlsx" aria-label="选择文件" disabled={!editable}
      onChange={(event) => {
        if (!editable) return;
        setFile(event.target.files?.[0] ?? null);
        setLocalError('');
        setPhase('idle');
      }} />
    <Button type="primary" aria-label="上传并解析" aria-busy={phase === 'pending'}
      disabled={!allowed || !file || busy || phase !== 'idle'} loading={phase === 'pending'}
      onClick={() => { void upload(); }}>上传并解析</Button>
    {localError && <Alert type="warning" message={localError} />}
    {phase === 'rejected' && <Alert type="warning" message="文件过大，请重新选择文件。" />}
    {phase === 'uncertain' && <Alert type="warning"
      message="无法确认上传是否已受理，请先到任务中心核对，请勿重复上传。"
      description={<Link to="/tasks">到任务中心核对</Link>} />}
    {phase === 'accepted' && <Alert type="info" message="已提交上传与解析任务，受理不代表解析完成。" />}
  </Space></Card>;
}
