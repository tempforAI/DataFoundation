import { Tag } from 'antd';
import type { ReactElement } from 'react';

const SENSITIVITY = {
  public: { title: '公开', color: 'default' },
  internal: { title: '内部', color: 'blue' },
  masked: { title: '敏感', color: 'orange' },
  secret: { title: '机密', color: 'red' },
} as const;
export function SensitivityTag({ value }: { value: string }): ReactElement {
  const entry = Object.hasOwn(SENSITIVITY, value) ? SENSITIVITY[value as keyof typeof SENSITIVITY] : undefined;
  return <Tag color={entry?.color ?? 'default'}>{entry?.title ?? '未确认'}</Tag>;
}

export function businessTime(value: string, timezone: string, seconds = false): string {
  if (!Number.isFinite(Date.parse(value))) return '—';
  try {
    const fmt = new Intl.DateTimeFormat('zh-CN', {
      timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', ...(seconds ? { second: '2-digit' } : {}),
      hourCycle: 'h23',
    });
    const p = Object.fromEntries(fmt.formatToParts(new Date(value)).map((part) => [part.type, part.value]));
    return p.year + '-' + p.month + '-' + p.day + ' ' + p.hour + ':' + p.minute + (seconds ? ':' + p.second : '');
  } catch {
    return '—';
  }
}
