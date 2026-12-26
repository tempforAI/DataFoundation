import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import { AccessAudit, filterQuery } from './Audit';
const fake=vi.hoisted(()=>({request:vi.fn<(method:string,path:string)=>Promise<unknown>>()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:fake.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{timezone:'UTC'}})}));
beforeEach(()=>{fake.request.mockReset();vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
it('requires bounded time and sends exact pagination/filter fields',()=>{
  const result=new URLSearchParams(filterQuery({from:'2026-12-01T00:00:00Z',to:'2026-12-02T00:00:00Z',principal_id:'a',status:'ok'},2));
  expect(result.get('from')).toBe('2026-12-01T00:00:00.000Z');expect(result.get('offset')).toBe('50');expect(result.get('principal_id')).toBe('a');
  expect(()=>filterQuery({from:'2026-11-01T00:00:00Z',to:'2026-12-04T00:00:00Z'},1)).toThrow();
});
it('does not advertise an actual incomplete or failed integrity check as success',async()=>{
  fake.request.mockImplementation(async(_method,path)=>path==='/audit/integrity'?{last_anchor_at:null,latest_check:{status:'unverified',checked_at:null,anchors_checked:1}}:{items:[],total:0});
  render(<AccessAudit/>);
  expect(await screen.findByText('尚无完整的双链锚定校验结果')).toBeTruthy();
  expect(screen.queryByText(/最近一次锚定校验：通过/)).toBeNull();
});
