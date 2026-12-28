import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { Notification } from '../tasks/workModel';
import { Notifications } from './Notifications';

const fake = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request,
}));
vi.mock('../../app/session', () => ({ useSession: () => ({ me: { timezone: 'Asia/Shanghai' } }) }));

const notes: Notification[] = Array.from({ length: 61 }, (_, index) => ({
  id: '00000000-0000-4000-8000-' + String(index + 1).padStart(12, '0'),
  kind: 'system', title: '合成通知 ' + String(index + 1), body: '本人普通合成通知',
  link: '', ref: { type: '', id: '' }, read: false,
  created_at: new Date(Date.UTC(2026, 11, 24, 0, -index)).toISOString(),
}));

beforeEach(() => {
  fake.request.mockReset().mockImplementation(async (_method, path) => {
    const params = new URLSearchParams(path.split('?')[1]);
    const offset = Number(params.get('offset')), limit = Number(params.get('limit'));
    return { items: notes.slice(offset, offset + limit), total: notes.length, unread_count: notes.length };
  });
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});
afterEach(() => {
  cleanup();
  expect(fake.request.mock.calls.every(([method, path]) => method === 'GET' && path.startsWith('/notifications?'))).toBe(true);
  vi.unstubAllGlobals();
});

function LocationControls(): ReactElement {
  const location = useLocation(), navigate = useNavigate();
  return <>
    <output data-testid="notification-location">{location.search}</output>
    <button onClick={() => navigate(-1)}>返回上一通知页</button>
    <button onClick={() => navigate(1)}>前往下一通知页</button>
  </>;
}
function mount(entry: string): void {
  render(<MemoryRouter initialEntries={[entry]}><Notifications /><LocationControls /></MemoryRouter>);
}
function noteId(index: number): string {
  const note = notes[index];
  if (!note) throw new Error('Missing synthetic notification fixture');
  return note.id;
}
function locationParams(): Record<string, string> {
  return Object.fromEntries(new URLSearchParams(screen.getByTestId('notification-location').textContent ?? ''));
}

it('restores unread notification paging from the URL and keeps browser history', async () => {
  mount('/notifications?tab=feed&unread=true&offset=30');
  await screen.findByText('合成通知 31');
  expect(screen.getByRole('checkbox', { name: '只看未读' })).toHaveProperty('checked', true);
  expect(fake.request).toHaveBeenCalledWith('GET', '/notifications?unread=true&limit=30&offset=30', expect.objectContaining({ signal: expect.anything() }));

  fireEvent.click(screen.getByRole('checkbox', { name: '选择通知 ' + noteId(30) }));
  expect(screen.getByRole('button', { name: '选中标为已读' })).toHaveProperty('disabled', false);
  fireEvent.click(await screen.findByTitle('3'));
  await screen.findByText('合成通知 61');
  expect(screen.getByRole('button', { name: '选中标为已读' })).toHaveProperty('disabled', true);
  fireEvent.click(screen.getByRole('checkbox', { name: '选择通知 ' + noteId(60) }));
  expect(locationParams()).toEqual({ tab: 'feed', unread: 'true', offset: '60' });
  expect(fake.request).toHaveBeenLastCalledWith('GET', '/notifications?unread=true&limit=30&offset=60', expect.objectContaining({ signal: expect.anything() }));

  fireEvent.click(screen.getByRole('button', { name: '返回上一通知页' }));
  await screen.findByText('合成通知 31');
  expect(locationParams()).toEqual({ tab: 'feed', unread: 'true', offset: '30' });
  expect(screen.getByRole('checkbox', { name: '只看未读' })).toHaveProperty('checked', true);
  expect(fake.request).toHaveBeenLastCalledWith('GET', '/notifications?unread=true&limit=30&offset=30', expect.objectContaining({ signal: expect.anything() }));
  expect(screen.getByRole('checkbox', { name: '选择通知 ' + noteId(30) })).toHaveProperty('checked', false);
  expect(screen.getByRole('button', { name: '选中标为已读' })).toHaveProperty('disabled', true);

  fireEvent.click(screen.getByRole('button', { name: '前往下一通知页' }));
  await screen.findByText('合成通知 61');
  expect(screen.getByRole('checkbox', { name: '选择通知 ' + noteId(60) })).toHaveProperty('checked', false);
  expect(screen.getByRole('button', { name: '选中标为已读' })).toHaveProperty('disabled', true);
});

it('resets the notification offset when toggling unread and keeps the default GET shape', async () => {
  mount('/notifications?tab=feed&offset=30');
  await screen.findByText('合成通知 31');
  expect(fake.request).toHaveBeenCalledWith('GET', '/notifications?unread=false&limit=30&offset=30', expect.objectContaining({ signal: expect.anything() }));

  fireEvent.click(screen.getByRole('checkbox', { name: '只看未读' }));
  await screen.findByText('合成通知 1');
  expect(locationParams()).toEqual({ tab: 'feed', unread: 'true' });
  expect(fake.request).toHaveBeenLastCalledWith('GET', '/notifications?unread=true&limit=30&offset=0', expect.objectContaining({ signal: expect.anything() }));
  fireEvent.click(screen.getByRole('checkbox', { name: '选择通知 ' + noteId(0) }));

  fireEvent.click(screen.getByRole('button', { name: '返回上一通知页' }));
  await screen.findByText('合成通知 31');
  expect(locationParams()).toEqual({ tab: 'feed', offset: '30' });
  expect(screen.getByRole('button', { name: '选中标为已读' })).toHaveProperty('disabled', true);
  fireEvent.click(screen.getByRole('button', { name: '前往下一通知页' }));
  await screen.findByText('合成通知 1');
  expect(locationParams()).toEqual({ tab: 'feed', unread: 'true' });
  expect(screen.getByRole('checkbox', { name: '选择通知 ' + noteId(0) })).toHaveProperty('checked', false);
  expect(screen.getByRole('button', { name: '选中标为已读' })).toHaveProperty('disabled', true);

  fireEvent.click(await screen.findByTitle('2'));
  await screen.findByText('合成通知 31');
  expect(locationParams()).toEqual({ tab: 'feed', unread: 'true', offset: '30' });
  fireEvent.click(screen.getByRole('checkbox', { name: '只看未读' }));
  await waitFor(() => expect(locationParams()).toEqual({ tab: 'feed' }));
  await screen.findByText('合成通知 1');
  expect(screen.getByRole('checkbox', { name: '只看未读' })).toHaveProperty('checked', false);
  expect(fake.request).toHaveBeenLastCalledWith('GET', '/notifications?unread=false&limit=30&offset=0', expect.objectContaining({ signal: expect.anything() }));
});
