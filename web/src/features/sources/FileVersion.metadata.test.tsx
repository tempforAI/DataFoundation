import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { FileVersion } from './FileVersion';
import type { Source } from './types';

const mocks = vi.hoisted(() => ({ request: vi.fn<(method: string, path: string) => Promise<unknown>>() }));
vi.mock('../../app/session', () => ({
  useSession: () => ({
    me: { features: ['df.source.manage'], deployment: { worker: true }, timezone: 'UTC' },
  }),
}));
vi.mock('../../api/client', async () => ({ ...await vi.importActual<typeof ClientModule>('../../api/client'), request: mocks.request }));

type FileVersionResult = components['schemas']['FileVersionResponse'];
const versionId = '00000000-0000-4000-8000-000000000003';
const sourceId = '00000000-0000-4000-8000-000000000002';
const source: Source = {
  id: sourceId, key: 'fixture', name: '合成文件', type: 'file', description: '',
  config: {}, config_redacted: false, credentials: {}, allow_actions: false,
  max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'enabled',
  connectivity: { status: 'ok', category: 'ok', checked_at: null, config_version_tested: 1, needs_retest: false },
  discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: null, truncated: false },
  config_version: 1, owner: { id: 'owner', name: '合成成员' },
  created_at: '2026-12-24T00:00:00Z', updated_at: '2026-12-24T00:00:00Z',
  network: {}, my_actions: ['discover'],
};
function file(overrides: Partial<FileVersionResult> = {}): FileVersionResult {
  return {
    id: versionId, source_id: sourceId, file_name: 'synthetic.csv',
    size_bytes: 43, sha256: '0'.repeat(64), format: 'csv', encoding: 'utf-8',
    encoding_confidence: 1, options: {}, status: 'ready', error_code: '', error_details: null,
    job_id: null, original_deleted_at: null, created_at: '2026-12-24T00:00:00Z',
    parsed_at: '2026-12-24T00:00:01Z',
    sheets: [{
      name: 'CSV', hidden: false, selected: true, rows: 2, cols: 2,
      columns: [{ name: 'code', type: 'string' }, { name: 'amount', logical_type: 'decimal(7,3)' }],
    }],
    ...overrides,
  };
}
async function renderFile(value: FileVersionResult): Promise<void> {
  mocks.request.mockImplementation(async (method, path) => {
    if (method === 'GET' && path === '/file-versions/' + versionId) return value;
    if (method === 'GET' && path === '/sources/' + sourceId) return source;
    throw new Error('Unexpected fixture request');
  });
  render(<MemoryRouter initialEntries={['/file-versions/' + versionId]}>
    <Routes><Route path="/file-versions/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter>);
  await screen.findByText(value.file_name);
  await waitFor(() => expect(mocks.request.mock.calls.map(([method, path]) => [method, path])).toEqual([
    ['GET', '/file-versions/' + versionId], ['GET', '/sources/' + sourceId],
  ]));
}

beforeEach(() => {
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  mocks.request.mockReset();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  expect(mocks.request.mock.calls.every(([method]) => method === 'GET')).toBe(true);
});

it('shows the returned CSV encoding and sheet dimensions on the file-version route without landing', async () => {
  await renderFile(file());
  expect(screen.getByText('编码：utf-8')).toBeTruthy();
  expect(screen.getByText('2 行')).toBeTruthy();
  expect(screen.getByText('2 列')).toBeTruthy();
  expect(screen.getByText('amount · decimal(7,3)')).toBeTruthy();
  expect(screen.getByRole('link', { name: '返回数据源' }).getAttribute('href')).toBe('/sources/' + sourceId);
  expect(screen.queryByRole('checkbox', { name: '选择落地' })).toBeNull();
  expect(screen.queryByRole('button', { name: '确认落地' })).toBeNull();
});

it('shows XLSX sheet dimensions including zero columns and retains the hidden-sheet label', async () => {
  await renderFile(file({
    file_name: 'synthetic.xlsx', format: 'xlsx', encoding: '', encoding_confidence: null,
    sheets: [
      { name: 'Sales', hidden: false, selected: true, rows: 3, cols: 2, columns: [{ name: 'code', type: 'string' }, { name: 'amount', type: 'decimal' }] },
      { name: 'Empty', hidden: false, selected: true, rows: 0, cols: 0, columns: [] },
      { name: 'Notes', hidden: true, selected: false },
    ],
  }));
  expect(screen.getByText('Sales', { exact: true })).toBeTruthy();
  expect(screen.getByText('Notes', { exact: true })).toBeTruthy();
  expect(screen.getByText('2 列')).toBeTruthy();
  expect(screen.getByText('0 列')).toBeTruthy();
  expect(screen.getByText('0 行')).toBeTruthy();
  const hiddenSheet = screen.getByText('Notes', { exact: true }).closest('li, .ant-list-item');
  expect(hiddenSheet).toBeInstanceOf(HTMLElement);
  expect(within(hiddenSheet as HTMLElement).getByText('隐藏工作表')).toBeTruthy();
  expect(within(hiddenSheet as HTMLElement).queryByText(/^\d+ [行列]$/)).toBeNull();
  expect(screen.queryByText(/^编码：/)).toBeNull();
  expect(screen.queryByRole('checkbox', { name: '选择落地' })).toBeNull();
});

it('does not invent CSV encoding or column totals when metadata was not returned', async () => {
  await renderFile(file({
    encoding: ' ', encoding_confidence: null,
    sheets: [{ name: 'CSV', selected: true, columns: [{ name: 'legacy_code', type: 'string' }] }],
  }));
  expect(screen.getByText('legacy_code · string')).toBeTruthy();
  expect(screen.queryByText(/^编码：/)).toBeNull();
  expect(screen.queryByText(/^\d+ 列$/)).toBeNull();
});
