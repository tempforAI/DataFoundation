import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { Run } from './model';
import { ActionRuns } from './ActionRuns';

const fake=vi.hoisted(()=>({timezone:'Asia/Shanghai',memberId:'00000000-0000-4000-8000-000000000042',request:vi.fn<(method:string,path:string)=>Promise<unknown>>()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:fake.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{user:{id:fake.memberId},features:[],timezone:fake.timezone}})}));
beforeEach(()=>{
  fake.timezone='Asia/Shanghai';
  fake.request.mockReset().mockResolvedValue({items:[],total:0});
  vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  expect(fake.request.mock.calls.every(([method,path])=>method==='GET'&&path.startsWith('/action-runs?'))).toBe(true);
  vi.unstubAllGlobals();
});

function mount():void {render(<MemoryRouter><ActionRuns/></MemoryRouter>);}
function edit(label:string,value:string):void {fireEvent.change(screen.getByLabelText(label),{target:{value}});}
function search():void {fireEvent.click(screen.getByRole('button',{name:/^查\s*询$/}));}
function query():Record<string,string> {
  const last=fake.request.mock.lastCall;
  return Object.fromEntries(new URLSearchParams(last?.[1].split('?')[1]??''));
}

it('keeps optional Shanghai start and the selected action through pagination',async()=>{
  const actionId='00000000-0000-4000-8000-000000000001';
  const rows:Run[]=Array.from({length:31},(_,i):Run=>({
    id:'00000000-0000-4000-8000-'+String(i+1).padStart(12,'0'),
    action:{id:actionId,name:'Fixture action',key:'fixture',version:1},channel:'web',
    requested_by:{id:fake.memberId,name:'Member'},confirmed_by:{id:fake.memberId,name:'Member'},external_ref:null,
    params_masked:{},turn_id:null,trial:false,status:'succeeded',previewable:true,preview_affected_rows:1,
    affected_rows:1,http_status:null,response_excerpt:'',error:null,
    created_at:'2026-02-01T00:30:00+08:00',expires_at:'2026-02-01T00:40:00+08:00',
    started_at:'2026-02-01T00:31:00+08:00',finished_at:'2026-02-01T00:32:00+08:00'
  }));
  fake.request.mockImplementation(async(_method,path)=>{
    const offset=Number(new URLSearchParams(path.split('?')[1]).get('offset'));
    return {items:rows.slice(offset,offset+30),total:rows.length};
  });
  mount();
  await waitFor(()=>expect(query()).toEqual({limit:'30',offset:'0'}));
  expect(await screen.findAllByText('Fixture action')).toHaveLength(30);
  edit('动作 UUID',actionId); edit('开始时间','2026-02-01T00:15'); search();
  const applied={limit:'30',offset:'0',action_id:actionId,from:'2026-02-01T00:15:00.000+08:00'};
  await waitFor(()=>expect(query()).toEqual(applied));
  fireEvent.click(await screen.findByTitle('2'));
  await waitFor(()=>expect(query()).toEqual({...applied,offset:'30'}));
  await waitFor(()=>expect(screen.getAllByText('Fixture action')).toHaveLength(1));
  expect(screen.getByText('时间筛选与结果均按业务时区 Asia/Shanghai 显示，开始或结束时间可留空。')).toBeTruthy();
});

it('sends an optional end without inventing a start',async()=>{
  fake.timezone='America/New_York';
  mount();
  await waitFor(()=>expect(query()).toEqual({limit:'30',offset:'0'}));
  edit('结束时间','2026-01-12T09:45'); search();
  await waitFor(()=>expect(query()).toEqual({limit:'30',offset:'0',to:'2026-01-12T09:45:00.000-05:00'}));
});

it('keeps a two-sided winter-to-summer interval and clears both bounds',async()=>{
  fake.timezone='America/New_York';
  mount();
  await waitFor(()=>expect(query()).toEqual({limit:'30',offset:'0'}));
  edit('开始时间','2026-01-12T09:00'); edit('结束时间','2026-07-12T10:15'); search();
  await waitFor(()=>expect(query()).toEqual({limit:'30',offset:'0',from:'2026-01-12T09:00:00.000-05:00',to:'2026-07-12T10:15:00.000-04:00'}));
  edit('开始时间',''); edit('结束时间',''); search();
  await waitFor(()=>expect(query()).toEqual({limit:'30',offset:'0'}));
});
