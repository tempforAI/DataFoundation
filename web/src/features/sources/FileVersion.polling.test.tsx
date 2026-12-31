import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import type { Me } from '../../app/session';
import { FileVersion } from './FileVersion';
import type { Source } from './types';

type FileResponse = components['schemas']['FileVersionResponse'];
type Phase = 'uploaded' | 'parsing' | 'ready' | 'failed';
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  network: vi.fn<() => Promise<never>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: fake.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me }) }));

const VERSION = '00000000-0000-4000-8000-000000000a01';
const OTHER = '00000000-0000-4000-8000-000000000a02';
const SOURCE = '00000000-0000-4000-8000-000000000a03';
const PARSE_JOB = '00000000-0000-4000-8000-000000000a04';
const USER = '00000000-0000-4000-8000-000000000a05';
const NEXT_USER = '00000000-0000-4000-8000-000000000a06';
const TENANT = '00000000-0000-4000-8000-000000000a07';
const OTHER_JOB = '00000000-0000-4000-8000-000000000a08';
const OWNER = '00000000-0000-4000-8000-000000000a09';

function member(): Me {
  return {
    user: { id: USER, name: '合成文件读者', email: 'poll-reader@example.invalid', identity: 'member' },
    tenant: { id: TENANT, name: '合成机构' },
    features: [],
    deployment: { mode: 'single', tier: 1, worker: true, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
    ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
    limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
    zens: { web_url: '' }, session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
    versions: { app: '0.1.0' }, notices: [],
  };
}
function source(): Source {
  return {
    id: SOURCE, key: 'synthetic_poll_file', name: '合成文件源', type: 'file', description: '',
    config: {}, config_redacted: false, credentials: {}, allow_actions: false,
    max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
    connectivity: { status: 'ok', category: 'ok', checked_at: null, config_version_tested: 1, needs_retest: false },
    discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: null, truncated: false },
    config_version: 1, owner: { id: OWNER, name: '合成文件源负责人' },
    created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
    network: { mode: 'direct' }, my_actions: ['discover'],
  };
}
function file(status: Phase, id = VERSION, column = 'poll_code'): FileResponse {
  const parsed = status === 'ready';
  return {
    id, source_id: SOURCE, file_name: id === VERSION ? 'synthetic-poll.csv' : 'other-poll.csv',
    size_bytes: 43, sha256: '0'.repeat(64), format: parsed ? 'csv' : null,
    encoding: parsed ? 'utf-8' : '', encoding_confidence: parsed ? 1 : null,
    options: { encoding: null, delimiter: 'auto', skip_rows: 0, header: true, format_hint: null, sheets: [] },
    status, error_code: status === 'failed' ? 'file_parse_failed' : '', error_details: null,
    job_id: id === VERSION ? PARSE_JOB : OTHER_JOB, original_deleted_at: null, created_at: '2026-12-24T00:00:00Z',
    parsed_at: parsed || status === 'failed' ? '2026-12-24T00:00:01Z' : null,
    sheets: parsed ? [{
      name: 'CSV', hidden: false, selected: true, rows: 2, cols: 1,
      columns: [{ name: column, type: 'string', logical_type: 'string' }],
    }] : [],
  };
}
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((finish) => { resolve = finish; });
  return { promise, resolve };
}
type Delayed = ReturnType<typeof deferred<FileResponse>>;
type Read = FileResponse | Delayed | ApiError;
let me: Me;
let hidden: boolean;
let plans: Record<string, Read[]>;
let delivered: FileResponse[];
let unexpected: string[];

function enqueue(id: string, ...reads: Read[]): void {
  plans[id] = reads;
}
function versionReads(id = VERSION): typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([method, path]) => method === 'GET' && path === '/file-versions/' + id);
}
function signal(index: number, id = VERSION): AbortSignal {
  const value = versionReads(id)[index]?.[2]?.signal;
  if (!value) throw new Error('Expected the original file-version request signal');
  return value;
}
function Fixture(): ReactElement {
  return <MemoryRouter initialEntries={['/file-versions/' + VERSION]}>
    <Link to={'/file-versions/' + OTHER}>另一合成文件版本</Link>
    <Routes><Route path="/file-versions/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter>;
}
async function advance(ms: number): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}
async function visible(value: boolean): Promise<void> {
  await act(async () => {
    hidden = !value;
    document.dispatchEvent(new Event('visibilitychange'));
  });
}
async function finish(pending: Delayed, value: FileResponse): Promise<void> {
  await act(async () => {
    pending.resolve(structuredClone(value));
    await pending.promise;
  });
  await advance(0);
}
async function refresh(): Promise<void> {
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ })); });
  await advance(0);
}
function readyPreview(column = 'poll_code', id = VERSION): void {
  expect(screen.getByText(id === VERSION ? 'synthetic-poll.csv' : 'other-poll.csv', { exact: true })).toBeTruthy();
  expect(screen.getByText('ready', { exact: true })).toBeTruthy();
  expect(screen.getByText(column + ' · string', { exact: true })).toBeTruthy();
}

beforeEach(() => {
  me = member(); hidden = false; plans = {}; delivered = []; unexpected = [];
  vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  vi.setSystemTime(new Date('2026-12-24T00:01:00Z'));
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => hidden ? 'hidden' : 'visible');
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  fake.network.mockReset().mockRejectedValue(new Error('No external network is part of this synthetic read-only fixture'));
  vi.stubGlobal('fetch', fake.network);
  fake.request.mockReset().mockImplementation(async (method, path) => {
    if (method === 'GET' && path === '/sources/' + SOURCE) return structuredClone(source());
    const id = path === '/file-versions/' + VERSION ? VERSION : path === '/file-versions/' + OTHER ? OTHER : null;
    if (method === 'GET' && id !== null) {
      const next = plans[id]?.shift();
      if (next !== undefined) {
        if (next instanceof ApiError) throw next;
        const value = 'promise' in next ? await next.promise : next;
        // The real client calls response.json(): each successful read is a new object.
        const response = structuredClone(value);
        delivered.push(response);
        return response;
      }
    }
    unexpected.push(method + ' ' + path);
    throw new Error('Request outside the fixed file-version and source projections');
  });
});
afterEach(() => {
  cleanup();
  expect(unexpected).toEqual([]);
  expect(fake.network).not.toHaveBeenCalled();
  expect(fake.request.mock.calls.every(([method, path, options]) => method === 'GET'
    && options?.body === undefined
    && (path === '/file-versions/' + VERSION || path === '/file-versions/' + OTHER || path === '/sources/' + SOURCE),
  )).toBe(true);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('waits for a slow automatic file read to settle before counting the next two seconds and showing its real preview', async () => {
  const slow = deferred<FileResponse>();
  enqueue(VERSION, file('uploaded'), slow, file('ready'));
  render(<Fixture />); await advance(0);
  expect(screen.getByText('uploaded', { exact: true })).toBeTruthy();
  expect(versionReads()).toHaveLength(1);
  await advance(1_999);
  expect(versionReads()).toHaveLength(1);
  await advance(1);
  expect(versionReads()).toHaveLength(2);
  const active = signal(1);
  expect(active.aborted).toBe(false);
  await advance(6_000);
  expect(versionReads()).toHaveLength(2);
  expect(active.aborted).toBe(false);
  await finish(slow, file('parsing'));
  expect(screen.getByText('parsing', { exact: true })).toBeTruthy();
  expect(delivered[1]).not.toBe(delivered[0]);
  await advance(1_999);
  expect(versionReads()).toHaveLength(2);
  expect(active.aborted).toBe(false);
  await advance(1);
  expect(versionReads()).toHaveLength(3);
  readyPreview();
  await advance(8_000);
  expect(versionReads()).toHaveLength(3);
  expect(fake.request.mock.calls.filter(([, path]) => path === '/sources/' + SOURCE)).toHaveLength(1);
});

it('cancels an idle automatic timer while hidden and starts a fresh two-second wait on visibility restoration', async () => {
  enqueue(VERSION, file('uploaded'), file('ready'));
  render(<Fixture />); await advance(0);
  await advance(1_500);
  await visible(false);
  await advance(6_000);
  expect(versionReads()).toHaveLength(1);
  expect(screen.getByText('uploaded', { exact: true })).toBeTruthy();
  await visible(true);
  await advance(1_999);
  expect(versionReads()).toHaveLength(1);
  await advance(1);
  expect(versionReads()).toHaveLength(2);
  readyPreview();
  await advance(6_000);
  expect(versionReads()).toHaveLength(2);
});

it('allows the current slow read to finish while hidden without sending another until a fresh visible delay', async () => {
  const slow = deferred<FileResponse>();
  const parsing = file('parsing');
  enqueue(VERSION, parsing, slow, file('ready'));
  render(<Fixture />); await advance(0); await advance(2_000);
  expect(versionReads()).toHaveLength(2);
  const active = signal(1);
  await visible(false); await advance(6_000);
  expect(active.aborted).toBe(false);
  expect(versionReads()).toHaveLength(2);
  await finish(slow, parsing);
  expect(delivered[1]).toEqual(delivered[0]);
  expect(delivered[1]).not.toBe(delivered[0]);
  expect(screen.getByText('parsing', { exact: true })).toBeTruthy();
  await advance(6_000);
  expect(versionReads()).toHaveLength(2);
  expect(active.aborted).toBe(false);
  await visible(true); await advance(1_999);
  expect(versionReads()).toHaveLength(2);
  await advance(1);
  expect(versionReads()).toHaveLength(3);
  readyPreview();
  await advance(6_000);
  expect(versionReads()).toHaveLength(3);
});

it('keeps initial and explicitly requested reads independent of the hidden automatic timer', async () => {
  hidden = true;
  const first = deferred<FileResponse>();
  enqueue(VERSION, first, file('ready'));
  render(<Fixture />); await advance(0);
  expect(versionReads()).toHaveLength(1);
  const initial = signal(0);
  await advance(6_000);
  expect(versionReads()).toHaveLength(1);
  expect(initial.aborted).toBe(false);
  await finish(first, file('parsing'));
  expect(screen.getByText('parsing', { exact: true })).toBeTruthy();
  await advance(6_000);
  expect(versionReads()).toHaveLength(1);
  await refresh();
  expect(versionReads()).toHaveLength(2);
  readyPreview();
  await visible(true); await advance(6_000);
  expect(versionReads()).toHaveLength(2);
});

it('stops at a returned failed parse or read error and resumes only after the original explicit manual retry', async () => {
  enqueue(VERSION, file('parsing'), file('failed'));
  enqueue(OTHER, new ApiError({ status: 500, code: 'internal_error', message: '服务器内部错误' }),
    file('parsing', OTHER), file('ready', OTHER, 'other_code'));
  render(<Fixture />); await advance(0); await advance(2_000);
  expect(versionReads()).toHaveLength(2);
  expect(screen.getByText('failed', { exact: true })).toBeTruthy();
  expect(screen.getByText('解析未完成：file_parse_failed', { exact: true })).toBeTruthy();
  await advance(8_000);
  expect(versionReads()).toHaveLength(2);
  expect(screen.getByRole('button', { name: /^刷\s*新$/ })).toBeTruthy();
  await act(async () => { fireEvent.click(screen.getByRole('link', { name: '另一合成文件版本' })); });
  await advance(0);
  expect(versionReads(OTHER)).toHaveLength(1);
  expect(screen.getByText('internal_error', { exact: true })).toBeTruthy();
  await advance(8_000);
  expect(versionReads(OTHER)).toHaveLength(1);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /^重\s*试$/ })); });
  await advance(0);
  expect(versionReads(OTHER)).toHaveLength(2);
  expect(screen.getByText('parsing', { exact: true })).toBeTruthy();
  await advance(1_999);
  expect(versionReads(OTHER)).toHaveLength(2);
  await advance(1);
  expect(versionReads(OTHER)).toHaveLength(3);
  readyPreview('other_code', OTHER);
  expect(screen.queryByText('internal_error', { exact: true })).toBeNull();
  await advance(6_000);
  expect(versionReads(OTHER)).toHaveLength(3);
  expect(versionReads()).toHaveLength(2);
});

it('does not poll an initially ready version and preserves its original explicit metadata refresh', async () => {
  enqueue(VERSION, file('ready'), file('ready'));
  render(<Fixture />); await advance(0);
  readyPreview();
  await advance(8_000);
  expect(versionReads()).toHaveLength(1);
  await refresh();
  expect(versionReads()).toHaveLength(2);
  readyPreview();
  expect(delivered[1]).toEqual(delivered[0]);
  expect(delivered[1]).not.toBe(delivered[0]);
  await advance(8_000);
  expect(versionReads()).toHaveLength(2);
});

it('aborts an abandoned version read and ignores its late preview without restarting after navigation or unmount', async () => {
  const abandoned = deferred<FileResponse>();
  enqueue(VERSION, file('uploaded'), abandoned);
  enqueue(OTHER, file('ready', OTHER, 'other_code'));
  const page = render(<Fixture />); await advance(0); await advance(2_000);
  expect(versionReads()).toHaveLength(2);
  const oldSignal = signal(1);
  await act(async () => { fireEvent.click(screen.getByRole('link', { name: '另一合成文件版本' })); });
  await advance(0);
  expect(oldSignal.aborted).toBe(true);
  expect(versionReads(OTHER)).toHaveLength(1);
  readyPreview('other_code', OTHER);
  await finish(abandoned, file('ready'));
  expect(screen.queryByText('synthetic-poll.csv', { exact: true })).toBeNull();
  expect(screen.queryByText('poll_code · string', { exact: true })).toBeNull();
  readyPreview('other_code', OTHER);
  await advance(8_000);
  expect(versionReads()).toHaveLength(2);
  expect(versionReads(OTHER)).toHaveLength(1);
  const currentSignal = signal(0, OTHER);
  page.unmount();
  expect(currentSignal.aborted).toBe(true);
  await visible(false); await visible(true); await advance(6_000);
  expect(versionReads()).toHaveLength(2);
  expect(versionReads(OTHER)).toHaveLength(1);
});

it('drops a previous identity read on the same version and does not reuse its late parsing response', async () => {
  const abandoned = deferred<FileResponse>();
  enqueue(VERSION, file('uploaded'), abandoned, file('ready', VERSION, 'current_identity_code'));
  const page = render(<Fixture />); await advance(0); await advance(2_000);
  expect(versionReads()).toHaveLength(2);
  const oldSignal = signal(1);
  me = { ...me, user: { ...me.user, id: NEXT_USER, name: '另一合成读者' } };
  await act(async () => { page.rerender(<Fixture />); });
  await advance(0);
  expect(oldSignal.aborted).toBe(true);
  expect(versionReads()).toHaveLength(3);
  readyPreview('current_identity_code');
  await finish(abandoned, file('parsing'));
  readyPreview('current_identity_code');
  expect(screen.queryByText('parsing', { exact: true })).toBeNull();
  expect(fake.request.mock.calls.filter(([, path]) => path === '/sources/' + SOURCE)).toHaveLength(2);
  await advance(8_000);
  expect(versionReads()).toHaveLength(3);
});
