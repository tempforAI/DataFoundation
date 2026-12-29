import { Button } from 'antd';
import type { ReactElement } from 'react';

export type RequestIdCopyStatus = 'idle' | 'pending' | 'success' | 'failure';

export function requestIdValue(value: unknown): string | null {
  return typeof value === 'string' && value.length === 36
    && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value)
    ? value : null;
}

export function RequestIdHint({ requestId, enabled, status, onCopy }: {
  requestId: string | null;
  enabled: boolean;
  status: RequestIdCopyStatus;
  onCopy: () => void;
}): ReactElement | null {
  const value = requestIdValue(requestId);
  if (value === null) return null;
  return <div style={{ marginTop: 8 }}>
    <span>请求编号 </span>
    <code style={{ userSelect: 'text', overflowWrap: 'anywhere' }}>{value}</code>
    {enabled ? <Button size="small" disabled={status === 'pending'} onClick={onCopy}
      style={{ marginLeft: 8 }}>复制请求编号</Button> : null}
    {enabled && (status === 'success' || status === 'failure') ? <div role="status">
      {status === 'success' ? '已复制请求编号' : '复制失败，请手动选择并复制请求编号。'}
    </div> : null}
  </div>;
}
