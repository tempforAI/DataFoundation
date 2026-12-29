import { Alert, Button, Result, Skeleton } from 'antd';
import { useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { ApiError } from '../api/client';
import { errorMessage } from '../api/errors';
import { RequestIdHint, requestIdValue } from './RequestIdHint';
import type { RequestIdCopyStatus } from './RequestIdHint';

type CopyState = { error: unknown; generation: number; enabled: boolean; status: RequestIdCopyStatus };

export function RequestError({ error, retry }: { error: unknown; retry?: () => void }): ReactElement {
  const [copy, setCopy] = useState<CopyState>(() => ({ error, generation: 0, enabled: true, status: 'idle' }));
  const operation = useRef(0);
  const blockedGeneration = useRef<number | null>(null);
  if (!Object.is(copy.error, error)) {
    setCopy({ error, generation: copy.generation + 1, enabled: true, status: 'idle' });
  }
  useLayoutEffect(() => () => { operation.current += 1; }, [error]);

  const requestId = error instanceof ApiError ? requestIdValue(error.requestId) : null;
  const copyRequestId = async (): Promise<void> => {
    if (requestId === null || !copy.enabled || copy.status === 'pending'
      || blockedGeneration.current === copy.generation) return;
    const currentOperation = ++operation.current;
    const generation = copy.generation;
    setCopy((current) => current.generation === generation && Object.is(current.error, error) && current.enabled
      ? { ...current, status: 'pending' } : current);
    const finish = (status: 'success' | 'failure'): void => {
      if (operation.current !== currentOperation) return;
      setCopy((current) => current.generation === generation && Object.is(current.error, error) && current.enabled
        ? { ...current, status } : current);
    };
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
        finish('failure');
        return;
      }
      await navigator.clipboard.writeText(requestId);
      finish('success');
    } catch {
      finish('failure');
    }
  };
  const retryRequest = (): void => {
    blockedGeneration.current = copy.generation;
    operation.current += 1;
    setCopy((current) => Object.is(current.error, error) ? { ...current, enabled: false, status: 'idle' } : current);
    retry?.();
  };
  const requestIdHint = requestId !== null && copy.enabled
    ? <RequestIdHint requestId={requestId} enabled={copy.enabled} status={copy.status}
      onCopy={() => { void copyRequestId(); }} />
    : null;

  if (error instanceof ApiError && (error.status === 404 || error.code.endsWith('_not_found'))) {
    return <Result status="404" title="找不到该对象，或你没有权限查看" subTitle={requestIdHint} />;
  }
  if (error instanceof ApiError && error.status === 403) {
    return <Result status="403" title={errorMessage(error)} subTitle={requestIdHint} />;
  }
  return <Alert type="error" showIcon message={errorMessage(error)}
    description={error instanceof ApiError ? <><span>{error.code}</span>{requestIdHint}</> : undefined}
    action={retry ? <Button onClick={retryRequest}>重试</Button> : undefined} />;
}

export function Loading({ children, busy }: { children: ReactNode; busy: boolean }): ReactElement {
  return busy ? <Skeleton active paragraph={{ rows: 4 }} /> : <>{children}</>;
}
