import { Alert, Space, Typography } from 'antd';
import { useCallback, useLayoutEffect, useState } from 'react';
import type { ReactElement } from 'react';
import { useTrackedJob } from '../tasks/useTrackedJob';
import { STATUS, validId } from '../tasks/workModel';
import type { Job } from '../tasks/workModel';

const PROGRESS_UNITS = new Set(['rows', 'files', 'objects', 'columns', 'items', 'batches', 'bytes', 'steps']);

export function concreteTrackingId(value: unknown): value is string {
  return typeof value === 'string' && value.length === 36 && validId(value)
    && value !== '00000000-0000-0000-0000-000000000000'
    && value.toLowerCase() !== 'ffffffff-ffff-ffff-ffff-ffffffffffff';
}

function objectValue(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function sourceDiscoveryJob(value: unknown, id: string, sourceId: string): value is Job {
  if (!objectValue(value) || !concreteTrackingId(value.id)
    || value.id.toLowerCase() !== id.toLowerCase() || value.kind !== 'source_discovery'
    || !objectValue(value.target) || value.target.type !== 'source'
    || !concreteTrackingId(value.target.id)
    || value.target.id.toLowerCase() !== sourceId.toLowerCase()) return false;
  return value.status === 'pending' || value.status === 'running' || value.status === 'done'
    || value.status === 'failed' || value.status === 'canceled';
}

function progressText(value: unknown): string | null {
  if (!objectValue(value) || typeof value.done !== 'number' || !Number.isSafeInteger(value.done)
    || typeof value.total !== 'number' || !Number.isSafeInteger(value.total)
    || value.done < 0 || value.total < 1 || value.done > value.total
    || typeof value.unit !== 'string' || !PROGRESS_UNITS.has(value.unit)) return null;
  return value.done + ' / ' + value.total + ' ' + value.unit;
}

function ReadDiscoveryJob({ id, sourceId, onUnavailable }: {
  id: string; sourceId: string; onUnavailable: () => void;
}): ReactElement {
  const detail = useTrackedJob(id);
  const job = sourceDiscoveryJob(detail.data, id, sourceId) ? detail.data : null;
  const unavailable = detail.error !== null || detail.data !== null && job === null;
  useLayoutEffect(() => {
    if (unavailable) onUnavailable();
  }, [unavailable, onUnavailable]);

  if (unavailable) return <Alert type="info" message="无法读取此来源已有发现任务。" />;
  if (job === null) return <Typography.Text>正在读取此来源已有发现任务</Typography.Text>;
  const progress = progressText(job.progress);
  return <Alert type="info" message="此来源已有发现任务" description={<Space direction="vertical">
    <Typography.Text>任务编号：{job.id}</Typography.Text>
    <Typography.Text>状态：<span>{STATUS[job.status]}</span></Typography.Text>
    {progress !== null && <Typography.Text>{progress}</Typography.Text>}
  </Space>} />;
}

/** Only the returned current source's existing job is read; no retry, search, or mutation. */
export function ExistingDiscoveryJob({ id, sourceId }: { id: string; sourceId: string }): ReactElement {
  const [unavailable, setUnavailable] = useState(false);
  const stop = useCallback(() => { setUnavailable(true); }, []);
  return <section aria-label="已有发现任务">
    {unavailable || !concreteTrackingId(id) || !concreteTrackingId(sourceId)
      ? <Alert type="info" message="无法读取此来源已有发现任务。" />
      : <ReadDiscoveryJob id={id} sourceId={sourceId} onUnavailable={stop} />}
  </section>;
}
