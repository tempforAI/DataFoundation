import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import { Suggestions } from './Suggestions';

type Suggestion = components['schemas']['SuggestionOut'];
type SuggestionsResponse = components['schemas']['Suggestions'];
const FIRST = '/catalog/suggestions?status=pending&limit=50';
const SECOND = FIRST + '&offset=50';
const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({
  useSession: () => ({ me: {
    features: ['df.dataset.manage'], ai: { provider: 'fake' },
  } }),
}));

function item(index: number): Suggestion {
  return {
    id: '00000000-0000-4000-8000-' + String(index + 100).padStart(12, '0'),
    dataset: { id: '00000000-0000-4000-8000-000000000001', name: 'raw.orders' },
    column_name: 'field_' + index, field: 'label',
    suggested_value: '字段中文名' + index, current_value: '原字段名' + index,
    source: 'rule', confidence: 1, evidence: '合成字段名称建议', status: 'pending',
    created_at: new Date(Date.UTC(2026, 11, 24, 0, 60 - index)).toISOString(),
  };
}
const items: Suggestion[] = Array.from({ length: 51 }, (_, i) => item(i + 1));

beforeEach(() => {
  fake.request.mockReset();
  fake.request.mockImplementation(async (method, path): Promise<SuggestionsResponse> => {
    expect(method).toBe('GET');
    if (path === FIRST) return { items: items.slice(0, 50), total: 51 };
    if (path === SECOND) return { items: items.slice(50), total: 51 };
    throw new Error('Unexpected ordinary suggestion request');
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request.mock.calls.every(([method]) => method === 'GET')).toBe(true);
  vi.unstubAllGlobals();
});

function mount(): void {
  render(<MemoryRouter><Suggestions /></MemoryRouter>);
}
function suggestionList(name: string): HTMLElement {
  const list = screen.getByText(name).closest('.ant-list');
  if (!(list instanceof HTMLElement)) throw new Error('Suggestion list is not rendered');
  return list;
}

it('pages the returned fifty-one suggestions and restores the original first-page GET', async () => {
  mount();
  await screen.findByText('raw.orders · field_1');
  expect(screen.getByText('待确认建议 · 51')).toBeTruthy();
  expect(within(suggestionList('raw.orders · field_1')).getAllByRole('listitem')).toHaveLength(50);
  expect(screen.queryByText('raw.orders · field_51')).toBeNull();

  fireEvent.click(screen.getByTitle('2'));
  await screen.findByText('raw.orders · field_51');
  expect(within(suggestionList('raw.orders · field_51')).getAllByRole('listitem')).toHaveLength(1);
  expect(screen.queryByText('raw.orders · field_1')).toBeNull();
  expect(screen.getByText('待确认建议 · 51')).toBeTruthy();

  fireEvent.click(screen.getByTitle('1'));
  await screen.findByText('raw.orders · field_1');
  expect(within(suggestionList('raw.orders · field_1')).getAllByRole('listitem')).toHaveLength(50);
  expect(screen.queryByText('raw.orders · field_51')).toBeNull();
  expect(fake.request.mock.calls.map(([method, path]) => [method, path])).toEqual([
    ['GET', FIRST], ['GET', SECOND], ['GET', FIRST],
  ]);
  expect(fake.request).toHaveBeenCalledWith('GET', SECOND, expect.objectContaining({ signal: expect.anything() }));
});

it('shows the documented empty suggestion state without inventing pages or items', async () => {
  fake.request.mockResolvedValue({ items: [], total: 0 });
  mount();
  await screen.findByText('没有待处理的编目建议');
  expect(screen.getByText('待确认建议 · 0')).toBeTruthy();
  expect(screen.queryAllByRole('listitem')).toHaveLength(0);
  expect(screen.queryByTitle('2')).toBeNull();
  expect(fake.request.mock.calls.map(([method, path]) => [method, path])).toEqual([['GET', FIRST]]);
});
