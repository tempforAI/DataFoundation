import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { components } from '../../api/schema';
import { FileVersion } from './FileVersion';
import type { Source } from './types';

const mocks = vi.hoisted(() => ({ read: vi.fn(), mutate: vi.fn(), retry: vi.fn() }));
vi.mock('../../shared/useRequest', () => ({ useRequest: mocks.read }));
vi.mock('../../app/session', () => ({
  useSession: () => ({
    me: { features: ['df.source.manage'], deployment: { worker: true }, timezone: 'UTC' },
  }),
}));
vi.mock('../../api/client', () => ({ request: mocks.mutate, ApiError: class extends Error {} }));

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
  network: {}, my_actions: ['discover', 'manage'],
};
const file: components['schemas']['FileVersionResponse'] = {
  id: versionId, source_id: sourceId, file_name: 'synthetic.csv',
  size_bytes: 43, sha256: '0'.repeat(64), format: 'csv', encoding: 'utf-8',
  encoding_confidence: 1, options: {}, status: 'ready', error_code: '', error_details: null,
  job_id: null, original_deleted_at: null, created_at: '2026-12-24T00:00:00Z',
  parsed_at: '2026-12-24T00:00:01Z',
  sheets: [{
    name: 'CSV', hidden: false, selected: true, rows: 3, cols: 3,
    columns: [
      { name: 'amount', type: 'decimal', logical_type: 'decimal(7,3)' },
      { name: 'legacy_amount', type: 'decimal' },
      { name: 'legacy_name' },
    ],
  }],
};

beforeEach(() => {
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  mocks.read.mockReset();
  mocks.mutate.mockReset();
  mocks.retry.mockReset();
  mocks.read.mockImplementation((path: string | null) => {
    if (path === '/file-versions/' + versionId) return { data: file, error: null, busy: false, retry: mocks.retry };
    if (path === '/sources/' + sourceId) return { data: source, error: null, busy: false, retry: mocks.retry };
    throw new Error('Unexpected synthetic read');
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('shows returned logical types and keeps legacy file preview metadata without guessing precision', () => {
  render(<MemoryRouter initialEntries={['/files/' + versionId]}>
    <Routes><Route path="/files/:id" element={<FileVersion />} /></Routes>
  </MemoryRouter>);
  expect(screen.getByText('amount · decimal(7,3)')).toBeTruthy();
  expect(screen.getByText('legacy_amount · decimal')).toBeTruthy();
  expect(screen.getByText('legacy_name', { exact: true })).toBeTruthy();
  expect(screen.getByText('3 行')).toBeTruthy();
  expect(screen.getByRole('link', { name: '返回数据源' }).getAttribute('href')).toBe('/sources/' + sourceId);
  expect(screen.getByRole('checkbox', { name: '选择落地' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: /^刷\s*新$/ }));
  expect(mocks.retry).toHaveBeenCalledTimes(1);
  expect(mocks.read).toHaveBeenCalledWith('/file-versions/' + versionId);
  expect(mocks.read).toHaveBeenCalledWith('/sources/' + sourceId);
  expect(mocks.mutate).not.toHaveBeenCalled();
});
