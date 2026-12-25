import { cleanup,fireEvent,render,screen,waitFor } from '@testing-library/react';
import { MemoryRouter,Route,Routes } from 'react-router';
import { afterEach,beforeEach,expect,it,vi } from 'vitest';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { SourceObjects } from './SourceObjects';
import type { Source } from './types';

const mock=vi.hoisted(()=>({request:vi.fn(),features:['df.dataset.manage'] as string[]}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:mock.features}})}));

const source:Source={id:'s',key:'source',name:'Synthetic',type:'postgresql',description:'',config:{},config_redacted:false,credentials:{},config_version:3,
  allow_actions:false,max_concurrency:2,query_timeout_seconds:30,lifecycle:'enabled',owner:{id:'u',name:'Member'},
  connectivity:{status:'ok',category:'',checked_at:null,config_version_tested:3,needs_retest:false},
  discovery:{status:'succeeded',discovered_at:'2026-12-24T00:00:00Z',last_seq:2,truncated:false},network:{},my_actions:['discover','manage'],
  created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T00:00:00Z'};
const list:components['schemas']['SourceObjects']={discovery:{id:'batch',seq:2,finished_at:'2026-12-24T00:00:00Z',truncated:false,diff:{}},
  items:[{id:'obj',schema_name:'public',object_name:'orders',object_kind:'table',primary_key:['id'],comment:'',hidden:false,columns:[]}],total:1};
beforeEach(()=>{
  mock.features=['df.dataset.manage'];mock.request.mockReset();
  mock.request.mockImplementation(async(method:string)=>method==='GET'?list:{id:'registered'});
  vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
function show(manages:boolean){return render(<MemoryRouter><Routes><Route path="/" element={<SourceObjects source={source} manages={manages}/>}/><Route path="/datasets/:id" element={<div>真实登记完成</div>}/></Routes></MemoryRouter>);}
it('registers the actual discovered object at the displayed source version only after explicit submit',async()=>{
  show(true);fireEvent.click(await screen.findByRole('button',{name:'登记数据集'}));
  expect(mock.request.mock.calls.some(([method])=>method==='POST')).toBe(false);
  fireEvent.change(screen.getByLabelText('显示名称（可选）'),{target:{value:'Orders'}});
  fireEvent.click(screen.getByRole('button',{name:/^登\s*记$/}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('POST','/datasets',{body:{source_id:'s',method:'table',source_config_version:3,object_id:'obj',label:'Orders',description:'',hidden_columns:[]}}));
  expect(await screen.findByText('真实登记完成')).toBeTruthy();
});
it('never exposes management/sample submission to a discover-only member',async()=>{
  show(false);expect(await screen.findByText('orders')).toBeTruthy();
  expect(screen.queryByRole('button',{name:'登记数据集'})).toBeNull();
  expect(screen.queryByRole('button',{name:'查看样本'})).toBeNull();
});
