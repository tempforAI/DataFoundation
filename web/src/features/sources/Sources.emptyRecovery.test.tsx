import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { Me } from '../../app/session';
import { Sources } from './Sources';
import type { Source, Sources as SourcesResult } from './types';

const mock = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
  fetch: vi.fn(() => { throw new Error('Unexpected real network request'); }),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: mock.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me }) }));

const me: Me = {
  user: { id: '74000000-0000-4000-8000-000000000001', name: '合成成员', email: 'member@example.invalid', identity: 'member' },
  tenant: { id: '74000000-0000-4000-8000-000000000002', name: '合成机构' },
  features: ['df.source.manage'],
  deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
  ai: { enabled: true, provider: 'fake' }, timezone: 'Asia/Shanghai', week_start: 'monday',
  limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
  zens: { web_url: 'https://main.example.invalid' },
  session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
  versions: { app: '0.1.0' }, notices: [],
};
function source(index: number, name: string): Source {
  return {
    id: '74000000-0000-4000-8000-' + String(index + 100).padStart(12, '0'),
    key: 'fixture_file_' + String(index), name, type: 'file', description: '',
    config: {}, config_redacted: false, credentials: {}, allow_actions: false,
    max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'draft', config_version: 1,
    connectivity: { status: 'unknown', category: 'unknown', checked_at: null, config_version_tested: null, needs_retest: true },
    discovery: { status: 'never', discovered_at: null, last_seq: null, truncated: false },
    owner: { id: me.user.id, name: me.user.name },
    created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:00:00Z',
    network: { mode: 'direct' }, my_actions: ['discover', 'manage'],
  };
}
const EMPTY: SourcesResult = { items: [], total: 0 };
const PRESENT = source(1, '合成文件 Present');
const ALPHA = source(2, '合成文件 Alpha');
const BETA = source(3, '合成文件 Beta');
const FIRST_PAGE = Array.from({ length: 20 }, (_, index) => source(index + 10, '合成文件 Alpha ' + String(index).padStart(2, '0')));
const LAST_PAGE = source(30, '合成文件 Alpha 20');
const FIRST = FIRST_PAGE[0];
if (FIRST === undefined) throw new Error('Missing fixed first-page source');

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve: ((value: T) => void) | undefined;
  let reject: ((reason: unknown) => void) | undefined;
  const promise = new Promise<T>((accept, decline) => { resolve = accept; reject = decline; });
  return {
    promise,
    resolve(value) {
      if (resolve === undefined) throw new Error('Missing deferred resolver');
      resolve(value);
    },
    reject(reason) {
      if (reject === undefined) throw new Error('Missing deferred rejecter');
      reject(reason);
    },
  };
}
function responses(entries: [string, SourcesResult][]): void {
  const returned = new Map(entries);
  mock.request.mockImplementation(async (method, path) => {
    const result = returned.get(path);
    if (method !== 'GET' || result === undefined) throw new Error('Unexpected fixed list request');
    return structuredClone(result);
  });
}
function expectPaths(paths: string[]): void {
  expect(mock.request.mock.calls.map(([method, path]) => [method, path])).toEqual(paths.map((path) => ['GET', path]));
}
function locationParams(): Record<string, string> {
  const text = screen.getByTestId('source-empty-location').textContent ?? '';
  return Object.fromEntries(new URLSearchParams(text.split('?')[1] ?? ''));
}
function input(): HTMLElement {
  return screen.getByLabelText('搜索数据源');
}
function noEmptyConclusion(): void {
  expect(screen.queryByText('没有符合条件的数据源', { exact: true })).toBeNull();
  expect(screen.queryByText('还没有数据源，或你无权查看', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: (name) => name === '清除筛选' })).toBeNull();
  expect(screen.queryByRole('button', { name: (name) => name === '返回第一页' })).toBeNull();
}
function HistoryControls(): ReactElement {
  const location = useLocation(), navigate = useNavigate();
  return <>
    <output data-testid="source-empty-location">{location.pathname + location.search}</output>
    <button onClick={() => { void navigate(-1); }}>返回上一筛选</button>
    <button onClick={() => { void navigate(1); }}>前进下一筛选</button>
    <button onClick={() => { void navigate('/sources?q=present&type=file'); }}>打开固定新筛选</button>
  </>;
}
function mount(entries: string[]): void {
  render(<MemoryRouter initialEntries={entries} initialIndex={entries.length - 1}>
    <Routes><Route path="/sources" element={<Sources />} /></Routes>
    <HistoryControls />
  </MemoryRouter>);
}

beforeEach(() => {
  mock.request.mockReset().mockRejectedValue(new Error('Unexpected fixed list request'));
  mock.fetch.mockClear();
  vi.stubGlobal('fetch', mock.fetch);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(mock.request.mock.calls.every(([method, path, options]) =>
    method === 'GET' && path.startsWith('/sources?') && options?.signal instanceof AbortSignal,
  )).toBe(true);
  expect(mock.fetch).not.toHaveBeenCalled();
  vi.unstubAllGlobals();
});

it('clears only the original filters after a real zero result and restores the applied form on Back', async () => {
  const filtered = '/sources?limit=50&offset=50&sort=-updated_at&q=missing&type=file&lifecycle=draft&connectivity=unknown';
  const cleared = '/sources?limit=50&offset=0&sort=-updated_at';
  responses([[filtered, EMPTY], [cleared, { items: [PRESENT], total: 1 }]]);
  mount(['/sources?q=missing&type=file&lifecycle=draft&connectivity=unknown&offset=50&limit=50&sort=-updated_at&view=compact']);

  await screen.findByText('没有符合条件的数据源', { exact: true });
  expect(input()).toHaveProperty('value', 'missing');
  expect(screen.queryByRole('button', { name: (name) => name === '返回第一页' })).toBeNull();
  expectPaths([filtered]);

  fireEvent.click(screen.getByRole('button', { name: (name) => name === '清除筛选' }));
  await screen.findByText(PRESENT.name);
  expect(locationParams()).toEqual({ limit: '50', sort: '-updated_at', view: 'compact' });
  expect(input()).toHaveProperty('value', '');
  expect(screen.getByText('全部类型', { selector: '.ant-select-selection-item' })).toBeTruthy();
  expect(screen.getByText('全部状态', { selector: '.ant-select-selection-item' })).toBeTruthy();
  expect(screen.getByText('全部连通状态', { selector: '.ant-select-selection-item' })).toBeTruthy();
  noEmptyConclusion();
  expectPaths([filtered, cleared]);

  fireEvent.click(screen.getByRole('button', { name: (name) => name === '返回上一筛选' }));
  await screen.findByText('没有符合条件的数据源', { exact: true });
  expect(locationParams()).toEqual({ q: 'missing', type: 'file', lifecycle: 'draft', connectivity: 'unknown', offset: '50', limit: '50', sort: '-updated_at', view: 'compact' });
  expect(input()).toHaveProperty('value', 'missing');
  expect(screen.getByText('文件', { selector: '.ant-select-selection-item' })).toBeTruthy();
  expect(screen.getByText('草稿', { selector: '.ant-select-selection-item' })).toBeTruthy();
  expect(screen.getByText('未知', { selector: '.ant-select-selection-item' })).toBeTruthy();
  expect(screen.getByRole('button', { name: (name) => name === '清除连通筛选' })).toBeTruthy();
  expectPaths([filtered, cleared, filtered]);
});

it('does not claim zero matches while pending or failed and keeps the original manual retry', async () => {
  const path = '/sources?limit=20&offset=0&sort=name&q=waiting&type=file';
  const pending = deferred<SourcesResult>();
  mock.request.mockImplementationOnce(() => pending.promise).mockImplementationOnce(async () => structuredClone(EMPTY));
  mount(['/sources?q=waiting&type=file']);

  await screen.findByText('正在读取数据源', { exact: true });
  noEmptyConclusion();
  expectPaths([path]);

  await act(async () => {
    pending.reject(new ApiError({ status: 500, code: 'internal_error', message: '合成读取失败', requestId: '74000000-0000-4000-8000-000000000003' }));
    await Promise.resolve();
  });
  await screen.findByText('internal_error', { exact: true });
  expect(screen.getByText('未取得数据源列表', { exact: true })).toBeTruthy();
  noEmptyConclusion();
  expectPaths([path]);

  fireEvent.click(screen.getByRole('button', { name: /^重\s*试$/ }));
  await screen.findByText('没有符合条件的数据源', { exact: true });
  expect(screen.getByRole('button', { name: (name) => name === '清除筛选' })).toBeTruthy();
  expect(screen.queryByText('未取得数据源列表', { exact: true })).toBeNull();
  expectPaths([path, path]);
});

it('distinguishes a valid empty page from zero matches and returns to page one only on an explicit click', async () => {
  const beyond = '/sources?limit=20&offset=40&sort=-updated_at&q=alpha&type=file&lifecycle=draft&connectivity=unknown';
  const first = '/sources?limit=20&offset=0&sort=-updated_at&q=alpha&type=file&lifecycle=draft&connectivity=unknown';
  responses([[beyond, { items: [], total: 21 }], [first, { items: FIRST_PAGE, total: 21 }]]);
  mount(['/sources?q=alpha&type=file&lifecycle=draft&connectivity=unknown&sort=-updated_at&limit=20&offset=40&view=compact']);

  await screen.findByText('当前页没有数据源', { exact: true });
  expect(screen.queryByText('没有符合条件的数据源', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: (name) => name === '清除筛选' })).toBeNull();
  expect(input()).toHaveProperty('value', 'alpha');
  expectPaths([beyond]);

  fireEvent.click(screen.getByRole('button', { name: (name) => name === '返回第一页' }));
  await screen.findByText(FIRST.name);
  expect(locationParams()).toEqual({ q: 'alpha', type: 'file', lifecycle: 'draft', connectivity: 'unknown', sort: '-updated_at', limit: '20', view: 'compact' });
  expect(input()).toHaveProperty('value', 'alpha');
  expect(screen.getByRole('button', { name: (name) => name === '清除连通筛选' })).toBeTruthy();
  noEmptyConclusion();
  expectPaths([beyond, first]);
});

it('preserves the original neutral wording and default request for a successful unfiltered zero result', async () => {
  const path = '/sources?limit=20&offset=0&sort=name';
  const returned = deferred<SourcesResult>();
  mock.request.mockImplementationOnce(() => returned.promise);
  mount(['/sources']);
  await act(async () => {
    returned.resolve(structuredClone(EMPTY));
    await returned.promise;
  });
  await screen.findByText('还没有数据源，或你无权查看', { exact: true });
  expect(screen.queryByText('没有符合条件的数据源', { exact: true })).toBeNull();
  expect(screen.queryByRole('button', { name: (name) => name === '清除筛选' })).toBeNull();
  expect(screen.queryByRole('button', { name: (name) => name === '返回第一页' })).toBeNull();
  expect(input()).toHaveProperty('value', '');
  expectPaths([path]);
});

it('restores committed search text on Back and Forward without an unfiltered request', async () => {
  const alpha = '/sources?limit=20&offset=0&sort=name&q=alpha&type=file';
  const beta = '/sources?limit=20&offset=0&sort=name&q=beta&type=file';
  responses([[alpha, { items: [ALPHA], total: 1 }], [beta, { items: [BETA], total: 1 }]]);
  mount(['/sources?q=alpha&type=file', '/sources?q=beta&type=file']);

  await screen.findByText(BETA.name);
  expect(input()).toHaveProperty('value', 'beta');
  expectPaths([beta]);
  fireEvent.click(screen.getByRole('button', { name: (name) => name === '返回上一筛选' }));
  await screen.findByText(ALPHA.name);
  expect(input()).toHaveProperty('value', 'alpha');
  expect(locationParams()).toEqual({ q: 'alpha', type: 'file' });
  expectPaths([beta, alpha]);
  fireEvent.click(screen.getByRole('button', { name: (name) => name === '前进下一筛选' }));
  await screen.findByText(BETA.name);
  expect(input()).toHaveProperty('value', 'beta');
  expect(locationParams()).toEqual({ q: 'beta', type: 'file' });
  expectPaths([beta, alpha, beta]);
});

it('keeps an unsubmitted search draft when only the page changes and never searches it automatically', async () => {
  const first = '/sources?limit=20&offset=0&sort=name&q=alpha&type=file';
  const second = '/sources?limit=20&offset=20&sort=name&q=alpha&type=file';
  responses([[first, { items: FIRST_PAGE, total: 21 }], [second, { items: [LAST_PAGE], total: 21 }]]);
  mount(['/sources?q=alpha&type=file&limit=20']);

  await screen.findByText(FIRST.name);
  fireEvent.change(input(), { target: { value: 'unsubmitted alpha draft' } });
  expect(input()).toHaveProperty('value', 'unsubmitted alpha draft');
  expectPaths([first]);
  fireEvent.click(screen.getByTitle('2'));
  await screen.findByText(LAST_PAGE.name);
  expect(input()).toHaveProperty('value', 'unsubmitted alpha draft');
  expect(locationParams()).toEqual({ q: 'alpha', type: 'file', limit: '20', offset: '20' });
  expectPaths([first, second]);

  fireEvent.click(screen.getByRole('button', { name: (name) => name === '返回上一筛选' }));
  await screen.findByText(FIRST.name);
  expect(input()).toHaveProperty('value', 'unsubmitted alpha draft');
  expect(locationParams()).toEqual({ q: 'alpha', type: 'file', limit: '20' });
  expectPaths([first, second, first]);
});

it('aborts the replaced list and ignores its late zero result without clearing the newer returned rows', async () => {
  const oldPath = '/sources?limit=20&offset=0&sort=name&q=missing&type=file';
  const nextPath = '/sources?limit=20&offset=0&sort=name&q=present&type=file';
  const pending = deferred<SourcesResult>();
  mock.request.mockImplementationOnce(() => pending.promise)
    .mockImplementationOnce(async () => structuredClone({ items: [PRESENT], total: 1 } satisfies SourcesResult));
  mount(['/sources?q=missing&type=file']);
  await waitFor(() => expect(mock.request).toHaveBeenCalledTimes(1));
  const signal = mock.request.mock.calls[0]?.[2]?.signal;
  if (signal === undefined) throw new Error('Missing original list abort signal');

  fireEvent.click(screen.getByRole('button', { name: (name) => name === '打开固定新筛选' }));
  await screen.findByText(PRESENT.name);
  expect(signal.aborted).toBe(true);
  expect(input()).toHaveProperty('value', 'present');
  await act(async () => {
    pending.resolve(structuredClone(EMPTY));
    await pending.promise;
  });
  expect(screen.getByText(PRESENT.name)).toBeTruthy();
  expect(locationParams()).toEqual({ q: 'present', type: 'file' });
  expect(input()).toHaveProperty('value', 'present');
  noEmptyConclusion();
  expectPaths([oldPath, nextPath]);
});
