import { useCallback, useEffect, useState } from 'react';
import { request } from '../api/client';

export function useRequest<T>(path: string | null): { data: T | null; error: unknown; busy: boolean; retry: () => void } {
  const [state, setState] = useState<{ path: string | null; data: T | null; error: unknown; busy: boolean }>(() => ({ path, data: null, error: null, busy: true }));
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((value) => value + 1), []);
  useEffect(() => {
    if (path === null) return;
    const ctrl = new AbortController();
    void request<T>('GET', path, { signal: ctrl.signal }).then(
      (data) => { if (!ctrl.signal.aborted) setState({ path, data, error: null, busy: false }); },
      (error: unknown) => { if (!ctrl.signal.aborted) setState({ path, data: null, error, busy: false }); },
    );
    return () => ctrl.abort();
  }, [path, attempt]);
  if (path === null) return { data: null, error: null, busy: false, retry };
  if (state.path !== path) return { data: null, error: null, busy: true, retry };
  return { ...state, retry };
}
