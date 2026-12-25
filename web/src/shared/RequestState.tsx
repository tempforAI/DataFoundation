import { Alert, Button, Result, Skeleton } from 'antd';
import type { ReactElement, ReactNode } from 'react';
import { ApiError } from '../api/client';
import { errorMessage } from '../api/errors';

export function RequestError({ error, retry }: { error: unknown; retry?: () => void }): ReactElement {
  if (error instanceof ApiError && (error.status === 404 || error.code.endsWith('_not_found'))) {
    return <Result status="404" title="找不到该对象，或你没有权限查看" />;
  }
  if (error instanceof ApiError && error.status === 403) return <Result status="403" title={errorMessage(error)} />;
  return <Alert type="error" showIcon message={errorMessage(error)}
    description={error instanceof ApiError ? [error.code, error.requestId].filter(Boolean).join(' · ') : undefined}
    action={retry ? <Button onClick={retry}>重试</Button> : undefined} />;
}

export function Loading({ children, busy }: { children: ReactNode; busy: boolean }): ReactElement {
  return busy ? <Skeleton active paragraph={{ rows: 4 }} /> : <>{children}</>;
}
