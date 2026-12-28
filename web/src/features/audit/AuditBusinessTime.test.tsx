import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { AccessAudit, OperationsAudit, filterQuery } from './Audit';
import { initialAuditRange, inputMinute } from './auditTime';

const fake = vi.hoisted(() => ({request: vi.fn<(method: string, path: string) => Promise<unknown>>()}));
vi.mock('../../api/client', async () => ({...await vi.importActual<typeof ClientModule>('../../api/client'), request: fake.request}));
vi.mock('../../app/session', () => ({useSession: () => ({me: {timezone: 'Asia/Shanghai'}})}));
beforeEach(() => {
  fake.request.mockReset().mockImplementation(async (_method, path) =>
    path === '/audit/integrity' ? {last_anchor_at: null, latest_check: null} : {items: [], total: 0});
  vi.stubGlobal('matchMedia', vi.fn(() => ({matches:false,addListener:vi.fn(),removeListener:vi.fn(),
    addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('keeps the last 24 actual hours across a tenant clock change', () => {
  const zone = 'America/New_York';
  const bounds = initialAuditRange(zone, Date.parse('2026-11-01T06:30:37Z'));
  expect(bounds).toEqual({from:'2026-10-31T02:30:00.000-04:00',to:'2026-11-01T01:30:00.000-05:00'});
  expect(inputMinute(bounds.to,zone)).toBe('2026-11-01T01:30');
  const query = new URLSearchParams(filterQuery(bounds, 1, zone));
  expect(query.get('to')).toBe(bounds.to);
  expect(Date.parse(bounds.to) - Date.parse(bounds.from)).toBe(24 * 60 * 60 * 1000);
});

it('uses the offset on the selected winter and summer dates', () => {
  for (const [month, offset] of [['01','-05:00'],['07','-04:00']] as const) {
    const prefix = '2026-' + month + '-12T';
    const query = new URLSearchParams(filterQuery({from:prefix+'09:00',to:prefix+'10:15',outcome:'ok'},2,'America/New_York'));
    expect(query.get('from')).toBe(prefix+'09:00:00.000'+offset);
    expect(query.get('to')).toBe(prefix+'10:15:00.000'+offset);
    expect(query.get('outcome')).toBe('ok');
    expect(query.get('offset')).toBe('50');
  }
});

it.each([
  ['access', AccessAudit],
  ['operations', OperationsAudit],
] as const)('applies Shanghai wall time to the %s audit GET', async (kind, Page) => {
  render(<Page/>);
  const from = screen.getByLabelText('起始时间');
  fireEvent.change(from,{target:{value:'2026-02-01T00:15'}});
  fireEvent.change(screen.getByLabelText('结束时间'),{target:{value:'2026-02-01T02:30'}});
  fireEvent.click(screen.getByRole('button',{name:'查询审计'}));
  const prefix = '/audit/'+kind+'?';
  await waitFor(() => {
    const queries = fake.request.mock.calls.filter(([method,path]) => method==='GET' && path.startsWith(prefix))
      .map(([,path]) => new URLSearchParams(path.slice(prefix.length)));
    const applied = queries.find(q => q.get('from') === '2026-02-01T00:15:00.000+08:00');
    expect(applied?.get('to')).toBe('2026-02-01T02:30:00.000+08:00');
    expect(applied?.get('offset')).toBe('0');
    expect(applied?.get('limit')).toBe('50');
  });
  expect(fake.request.mock.calls.every(([method,path]) => method==='GET' && (path=== '/audit/integrity' || path.startsWith(prefix)))).toBe(true);
  expect(screen.getByText('时间筛选和结果均按业务时区 Asia/Shanghai 显示。')).toBeTruthy();
});
