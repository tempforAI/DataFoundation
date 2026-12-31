import { useCallback, useEffect, useRef, useState } from 'react';
import { request } from '../../api/client';
import type { Job } from './workModel';

type ReadState = { id: string; data: Job | null; error: unknown; readSequence: number };

export function useTrackedJob(id: string): {
  data: Job | null; error: unknown; busy: boolean; retry: () => void;
  readSequence: number; getStartedSequence: () => number;
} {
  const [result, setResult] = useState<ReadState | null>(null);
  const manual = useRef<(() => void) | null>(null);
  const retry = useCallback(() => { manual.current?.(); }, []);
  const startedSequence = useRef(0);
  const getStartedSequence = useCallback(() => startedSequence.current, []);

  useEffect(() => {
    const opened = performance.now();
    const path = '/jobs/' + encodeURIComponent(id);
    let alive = true;
    let stopped = false;
    let timer: number | undefined;
    let active: AbortController | null = null;

    function clearTimer(): void {
      if (timer !== undefined) window.clearTimeout(timer);
      timer = undefined;
    }
    function abortRead(): void {
      const previous = active;
      active = null;
      previous?.abort();
    }
    async function read(): Promise<void> {
      if (!alive || stopped || document.hidden || active !== null) return;
      clearTimer();
      const ctl = new AbortController();
      active = ctl;
      const readSequence = ++startedSequence.current;
      try {
        const data = await request<Job>('GET', path, { signal: ctl.signal });
        if (!alive || ctl.signal.aborted) return;
        stopped = data.status !== 'pending' && data.status !== 'running';
        setResult({ id, data, error: null, readSequence });
      } catch (error: unknown) {
        if (!alive || ctl.signal.aborted) return;
        stopped = true;
        setResult({ id, data: null, error, readSequence });
      } finally {
        if (active === ctl) {
          active = null;
          if (alive && !stopped && !document.hidden) {
            const age = performance.now() - opened;
            const delay = age < 30_000 ? 2_000 : age < 300_000 ? 5_000 : 15_000;
            timer = window.setTimeout(() => { void read(); }, delay);
          }
        }
      }
    }
    function refresh(): void {
      clearTimer();
      abortRead();
      stopped = false;
      void read();
    }
    function visibility(): void {
      clearTimer();
      if (document.hidden) abortRead();
      else void read();
    }

    manual.current = refresh;
    document.addEventListener('visibilitychange', visibility);
    void read();
    return () => {
      alive = false;
      clearTimer();
      abortRead();
      manual.current = null;
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [id]);

  const current = result?.id === id ? result : null;
  return {
    data: current?.data ?? null, error: current?.error ?? null, busy: current === null, retry,
    readSequence: current?.readSequence ?? 0, getStartedSequence,
  };
}
