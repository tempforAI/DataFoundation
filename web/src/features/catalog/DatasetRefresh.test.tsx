import { cleanup,fireEvent,render,screen,waitFor } from '@testing-library/react';
import { afterEach,beforeEach,expect,it,vi } from 'vitest';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { DatasetRefresh } from './DatasetRefresh';

const mock=vi.hoisted(()=>({request:vi.fn()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
const ds:components['schemas']['DatasetDetail']={
  id:'dataset',kind:'federated',origin:'table',api_only:false,columns:[],description:'',name:'orders',label:'Orders',full_name:'sales.orders',
  freshness:{last_loaded_at:null,last_snapshot_id:null,stale:true},large_table:false,my_actions:['manage','discover'],owner:{id:'u',name:'Member'},policy_version:7,
  primary_key:['id'],quality_status:'unknown',required_filters:[],row_estimate:null,row_meaning:'',schema_drift:{reason:'changed'},source:null,source_config_version:3,
  space:'sales',storage:null,created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T01:00:00Z',upstream_deleted:false,
};
const review:components['schemas']['DirectRefreshOut']={...ds,policy_version:8,updated_at:'2026-12-24T02:00:00Z',refresh_pending:true,reviewable_new_columns:['new_a','new_b']};
beforeEach(()=>{
  mock.request.mockReset();vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
it('refreshes current structure, then explicitly selects only a reviewed new field using returned versions',async()=>{
  mock.request.mockResolvedValueOnce(review).mockResolvedValueOnce({...review,policy_version:9,refresh_pending:false,reviewable_new_columns:[]});
  render(<DatasetRefresh dataset={ds} manages onChanged={vi.fn()}/>);
  fireEvent.click(screen.getByRole('button',{name:'刷新字段结构'}));
  expect(mock.request).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'核对结构'}));
  await waitFor(()=>expect(mock.request).toHaveBeenNthCalledWith(1,'POST','/datasets/dataset/refresh',{body:{if_updated_at:ds.updated_at,policy_version:7,source_config_version:3,confirm_new_columns:[]}}));
  const select=await screen.findByRole('checkbox',{name:'new_b'});
  expect((select as HTMLInputElement).checked).toBe(false);
  const confirm=await screen.findByRole('button',{name:/登记选中字段/});
  await waitFor(()=>{expect(confirm.classList.contains('ant-btn-loading')).toBe(false);expect((confirm as HTMLButtonElement).disabled).toBe(true);});
  fireEvent.click(select);fireEvent.click(confirm);
  await waitFor(()=>expect(mock.request).toHaveBeenNthCalledWith(2,'POST','/datasets/dataset/refresh',{body:{if_updated_at:review.updated_at,policy_version:8,source_config_version:3,confirm_new_columns:['new_b']}}));
});
it('does not present refresh to a non-manager',()=>{
  render(<DatasetRefresh dataset={ds} manages={false} onChanged={vi.fn()}/>);
  expect(screen.queryByRole('button',{name:'刷新字段结构'})).toBeNull();
});
