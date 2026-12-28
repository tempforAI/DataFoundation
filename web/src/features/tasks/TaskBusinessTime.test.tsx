import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { Job } from './workModel';
import { Tasks } from './Tasks';

const fake = vi.hoisted(() => ({
  timezone: 'Asia/Shanghai',
  request: vi.fn<(method: string, path: string) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: { timezone: fake.timezone, features: [], user: { id: 'fixture' } } }),
}));
beforeEach(() => {
  fake.timezone = 'Asia/Shanghai';
  fake.request.mockReset().mockResolvedValue({ items: [], total: 0 });
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && path.startsWith('/jobs?'))).toBe(true);
  vi.unstubAllGlobals();
});

function mount(): void { render(<MemoryRouter><Tasks /></MemoryRouter>); }
function edit(label: string, value: string): void { fireEvent.change(screen.getByLabelText(label), { target: { value } }); }
function search(): void { fireEvent.click(screen.getByRole('button', { name: '查询任务' })); }
function query(): Record<string, string> {
  return Object.fromEntries(new URLSearchParams(fake.request.mock.lastCall?.[1].split('?')[1] ?? ''));
}

it('keeps Shanghai task time bounds and target through server pagination', async () => {
  const target = '00000000-0000-4000-8000-000000000042';
  const rows: Job[] = Array.from({ length: 31 }, (_, i): Job => ({
    id: '00000000-0000-4000-8000-' + String(i + 1).padStart(12, '0'),
    kind: 'ai_catalog', kind_label: 'Fixture task', target: { type: 'dataset', id: target },
    status: 'done', attempts: 1, max_attempts: 4, run_at: '2026-02-01T00:00:00Z',
    started_at: '2026-02-01T00:00:00Z', finished_at: '2026-02-01T00:00:01Z',
    progress: null, result: null, last_error: '', requested_by: null,
    cancelable: false, result_link: null, export_id: null,
  }));
  fake.request.mockImplementation(async (_method, path) => {
    const offset = Number(new URLSearchParams(path.split('?')[1]).get('offset'));
    return { items: rows.slice(offset, offset + 30), total: rows.length };
  });
  mount();
  await waitFor(() => expect(query()).toEqual({ mine: 'true', limit: '30', offset: '0' }));
  expect(fake.request.mock.calls[0]?.[1]).toBe('/jobs?mine=true&limit=30&offset=0');
  expect(await screen.findAllByText('Fixture task')).toHaveLength(30);
  edit('对象 UUID', target); edit('开始时间', '2026-02-01T00:15'); edit('结束时间', '2026-02-01T02:30'); search();
  const applied = {
    mine: 'true', limit: '30', offset: '0', target_id: target,
    from: '2026-02-01T00:15:00.000+08:00', to: '2026-02-01T02:30:00.000+08:00',
  };
  await waitFor(() => expect(query()).toEqual(applied));
  fireEvent.click(await screen.findByTitle('2'));
  await waitFor(() => expect(query()).toEqual({ ...applied, offset: '30' }));
  await waitFor(() => expect(screen.getAllByText('Fixture task')).toHaveLength(1));
  search();
  await waitFor(() => expect(query()).toEqual(applied));
  expect(screen.getByText('时间筛选与结果均按业务时区 Asia/Shanghai 显示，开始或结束时间可留空。')).toBeTruthy();
});

it('interprets an optional New York task end using its actual winter offset', async () => {
  fake.timezone = 'America/New_York';
  mount();
  await waitFor(() => expect(query()).toEqual({ mine: 'true', limit: '30', offset: '0' }));
  edit('结束时间', '2026-01-12T09:45'); search();
  await waitFor(() => expect(query()).toEqual({
    mine: 'true', limit: '30', offset: '0', to: '2026-01-12T09:45:00.000-05:00',
  }));
});

it('keeps task winter and summer offsets and clears optional bounds', async () => {
  fake.timezone = 'America/New_York';
  mount();
  await waitFor(() => expect(query()).toEqual({ mine: 'true', limit: '30', offset: '0' }));
  edit('开始时间', '2026-01-12T09:00'); search();
  await waitFor(() => expect(query()).toEqual({
    mine: 'true', limit: '30', offset: '0', from: '2026-01-12T09:00:00.000-05:00',
  }));
  edit('结束时间', '2026-07-12T10:15'); search();
  await waitFor(() => expect(query()).toEqual({
    mine: 'true', limit: '30', offset: '0',
    from: '2026-01-12T09:00:00.000-05:00', to: '2026-07-12T10:15:00.000-04:00',
  }));
  edit('开始时间', ''); edit('结束时间', ''); search();
  await waitFor(() => expect(query()).toEqual({ mine: 'true', limit: '30', offset: '0' }));
});
