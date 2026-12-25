import type { components } from '../../api/schema';
import { validId } from '../permissions/types';
export type QueryResponse = components['schemas']['QueryResponse'];

export function display(value: unknown): string {
  if (value === null) return '(空)';
  if (value === '') return '(空字符串)';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try { return JSON.stringify(value) ?? '—'; } catch { return '—'; }
}

export function visiblePageCsv(result: QueryResponse, page: number, size: number): string {
  function csv(value: unknown): string {
    // Protect spreadsheet imports from formula injection, without transforming
    // the data shown in the result table. Only the copied text gets this prefix.
    const original = value === null || value === undefined ? '' : display(value);
    const safe = typeof value === 'string' && /^[\s]*[=+\-@]/.test(original) ? "'" + original : original;
    return '"' + safe.replaceAll('"', '""') + '"';
  }
  return [result.columns.map((c) => csv(c.name)).join(','),
    ...result.rows.slice((page - 1) * size, page * size).map((row) =>
      result.columns.map((_column, i) => csv(row[i])).join(','))].join('\r\n');
}

export function exportAllowed(result: QueryResponse, actions: Map<string, string[]>, worker: boolean): boolean {
  return worker && result.applied.datasets.length > 0 &&
    result.applied.datasets.every((dataset) => actions.get(dataset.name)?.includes('export') === true);
}

export function safeDownloadPath(raw: string, id: string): string | null {
  if (!validId(id) || !raw.startsWith('/api/v1/exports/') || raw.includes('\\')) return null;
  try {
    const url = new URL(raw, 'https://local.invalid');
    if (url.origin !== 'https://local.invalid' || url.pathname !== `/api/v1/exports/${id}/download`
      || url.hash || url.username || url.password || url.searchParams.getAll('token').length !== 1
      || [...url.searchParams.keys()].some((key) => key !== 'token') || !url.searchParams.get('token')) return null;
    return url.pathname + url.search;
  } catch { return null; }
}

export type SqlTab = { id: string; sql: string };
export function restoreTabs(raw: string | null): SqlTab[] {
  if (!raw) return [];
  try {
    const values: unknown = JSON.parse(raw);
    if (!Array.isArray(values)) return [];
    return values.slice(0, 10).filter((item): item is string => typeof item === 'string' && item.length <= 100_000)
      .map((sql, index) => ({ id: String(index + 1), sql }));
  } catch { return []; }
}

/** UUIDv4 is only a per-query correlation ID, never user or tenant identity. */
export function newQueryId(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = ((bytes[6] ?? 0) & 15) | 64;
  bytes[8] = ((bytes[8] ?? 0) & 63) | 128;
  const hex = [...bytes].map((x) => x.toString(16).padStart(2, '0')).join('');
  return hex.slice(0,8) + '-' + hex.slice(8,12) + '-' + hex.slice(12,16)
    + '-' + hex.slice(16,20) + '-' + hex.slice(20);
}
