import { useEffect, useState } from 'react';
import type { ReactElement } from 'react';

function startedMillis(value: string | null): number | null {
  if (value === null) return null;
  const parts = /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.(\d{1,6}))?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.exec(value);
  if (parts === null) return null;
  const day = parts[1];
  const midnight = Date.parse(day + 'T00:00:00Z');
  const start = Date.parse(value);
  if (!Number.isFinite(midnight) || !Number.isFinite(start) || new Date(midnight).toISOString().slice(0, 10) !== day) return null;
  // The service can supply microseconds; round up to the browser's millisecond resolution.
  return start + (/[1-9]/.test((parts[2] ?? '').slice(3)) ? 1 : 0);
}

export function ElapsedJob({ startedAt }: { startedAt: string | null }): ReactElement {
  const started = startedMillis(startedAt);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (started === null) return;
    let timer: number | undefined;
    function stop(): void {
      if (timer !== undefined) window.clearInterval(timer);
      timer = undefined;
    }
    function tick(): void {
      if (!document.hidden) setNow(Date.now());
    }
    function visibility(): void {
      stop();
      if (!document.hidden) {
        tick();
        timer = window.setInterval(tick, 1_000);
      }
    }

    document.addEventListener('visibilitychange', visibility);
    if (!document.hidden) timer = window.setInterval(tick, 1_000);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [started]);

  if (started === null || !Number.isFinite(now) || now < started) return <span>运行中</span>;
  const seconds = Math.floor((now - started) / 1_000);
  const minutes = String(Math.floor(seconds / 60)).padStart(2, '0');
  const remainder = String(seconds % 60).padStart(2, '0');
  return <span>运行中 · 已用 {minutes}:{remainder}</span>;
}
