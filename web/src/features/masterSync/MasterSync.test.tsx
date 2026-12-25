import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { ApiError } from '../../api/client';
import { MasterSync, MasterSyncDetail } from './MasterSync';
import { MappingForm } from './MappingForm';
import { fileCandidate, initialDraft, inputOf, problemsPath } from './model';
import type { Detail, Mapping, Run } from './model';

const mock=vi.hoisted(()=>({request:vi.fn(),worker:true,cron:false,manual:undefined as boolean|undefined,features:['df.master_sync.manage','df.catalog.view']}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:mock.features,timezone:'UTC',
  deployment:{tier:1,worker:mock.worker}}}),useUnsaved:()=>undefined}));
const ID='00000000-0000-4000-8000-000000000001',DS='00000000-0000-4000-8000-000000000002';
const RID='00000000-0000-4000-8000-000000000003',JOB='00000000-0000-4000-8000-000000000004';
const NOW='2026-12-25T00:00:00Z';
const col:components['schemas']['CatalogColumn']={id:DS,name:'asset_code',label:'',description:'',
  logical_type:'string',engine_type:'VARCHAR',my_rule:'visible',nullable:false,removed:false,
  is_system:false,semantic_type:null,sensitivity:'internal',sensitivity_pending:false,
  sensitivity_auto_raised:false,suspected_credential:false,mask_fn:null,deprecated:false};
const source:Detail={id:DS,kind:'lake',storage:'file_snapshot',origin:'upload',api_only:false,
  columns:[col,{...col,id:RID,name:'hidden_phone',my_rule:'mask'}],description:'',name:'assets',label:'Asset file',
  full_name:'raw.assets',space:'raw',freshness:{last_loaded_at:NOW,last_snapshot_id:null,stale:false},
  large_table:false,my_actions:['discover','query'],owner:{id:ID,name:'Owner'},policy_version:null,
  primary_key:[],quality_status:'unknown',required_filters:[],row_estimate:10,row_meaning:'',
  schema_drift:null,source:null,source_config_version:null,created_at:NOW,updated_at:NOW,upstream_deleted:false};
const mapping:Mapping={id:ID,key:'assets',name:'资产同步',source_dataset_id:DS,object_type:'asset',
  identity:{mode:'identity',parts:[{property:'code',column:'asset_code'}]},fields:[],filter:'',
  schedule:{type:'manual'},delete_policy:{mode:'none'},batch_size:500,enabled:true,owner_id:ID,
  created_by:ID,created_at:NOW,updated_at:NOW,state:'ok',invalid_reason:null,last_run:null};
const run:Run={id:RID,master_sync_id:ID,trigger:'manual',full_reconcile:false,status:'succeeded',
  source_rows:10,invalid_rows:1,duplicate_rows:0,unchanged_skipped:1,sent:8,created:5,updated:3,
  unchanged_by_target:0,failed:0,missing_in_source:0,marked_deleted:0,problems_count:1,
  job_id:JOB,requested_by:ID,started_at:NOW,finished_at:NOW,created_at:NOW,error_code:'',error_message:''};
beforeEach(()=>{mock.request.mockReset();mock.worker=true;mock.cron=false;mock.manual=undefined;mock.features=['df.master_sync.manage','df.catalog.view'];
  vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),
    addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
function getFixture(method:string,path:string):unknown{
  if(method==='GET'&&path==='/master-syncs/capabilities')return {manual:mock.manual??mock.worker,cron:mock.cron,min_interval_seconds:120};
  if(method==='GET'&&path.startsWith('/datasets?'))return {items:[source,{...source,id:'other',storage:'ducklake'}],total:2};
  if(method==='GET'&&path==='/datasets/'+DS)return source;
  if(method==='GET'&&path.startsWith('/master-syncs?'))return {items:[mapping],total:1};
  if(method==='GET'&&path.includes('/runs?'))return {items:[run],total:1};
  if(method==='GET'&&path==='/master-syncs/'+ID)return mapping;
  throw new Error('unexpected fixture request '+method+' '+path);
}
it('filters actual source eligibility, hidden columns and large/unsupported details',()=>{
  expect(fileCandidate(source)).toBe(true);
  expect(fileCandidate({...source,row_estimate:10001})).toBe(false);
  expect(fileCandidate({...source,storage:'ducklake'})).toBe(false);
  expect(fileCandidate({...source,my_actions:['discover']})).toBe(false);
  const draft=initialDraft(mapping);
  expect(inputOf(draft,source,mapping)?.owner_id).toBe(ID);
  expect(inputOf({...draft,identity:[{property:'code',column:'hidden_phone'}]},source,mapping)).toBeNull();
  expect(inputOf(draft,{...source,row_estimate:null},mapping)).toBeNull();
  expect(problemsPath(ID,run)).toBe('/api/v1/master-syncs/'+ID+'/runs/'+RID+'/problems.csv');
  expect(problemsPath(ID,{...run,master_sync_id:DS})).toBeNull();
});
it('creates an actual scoped simple mapping with manual-only typed body',async()=>{
  mock.request.mockImplementation(async(method,path,options)=>method==='POST'&&options?mapping:getFixture(method,path));
  const saved=vi.fn();render(<MappingForm onClose={vi.fn()} onSaved={saved}/>);
  const select=await screen.findByRole('combobox',{name:'源文件快照'});
  await within(select).findByRole('option',{name:'raw.assets'});
  expect(within(select).getAllByRole('option')).toHaveLength(2);
  fireEvent.change(select,{target:{value:DS}});
  const identity=screen.getByRole('combobox',{name:'识别映射源字段 1'});
  await within(identity).findByRole('option',{name:'asset_code'});
  expect(within(identity).queryByRole('option',{name:'hidden_phone'})).toBeNull();
  fireEvent.change(screen.getByRole('textbox',{name:'映射 key'}),{target:{value:'assets'}});
  fireEvent.change(screen.getByRole('textbox',{name:'映射名称'}),{target:{value:'资产同步'}});
  fireEvent.change(screen.getByRole('textbox',{name:'目标对象 key'}),{target:{value:'asset'}});
  fireEvent.change(screen.getByRole('textbox',{name:'识别映射属性 1'}),{target:{value:'code'}});
  fireEvent.change(identity,{target:{value:'asset_code'}});
  fireEvent.click(screen.getByRole('button',{name:'字段映射移除 1'}));
  fireEvent.click(screen.getByRole('checkbox',{name:'启用手动运行（保存不执行同步）'}));
  expect(screen.queryByRole('combobox',{name:'运行方式'})).toBeNull();
  const button=screen.getByRole('button',{name:'保存手动映射'});
  expect((button as HTMLButtonElement).disabled).toBe(false);
  fireEvent.click(button);
  await waitFor(()=>expect(saved).toHaveBeenCalledWith(mapping));
  expect(mock.request).toHaveBeenCalledWith('POST','/master-syncs',{body:{
    key:'assets',name:'资产同步',source_dataset_id:DS,object_type:'asset',
    identity:{mode:'identity',parts:[{property:'code',column:'asset_code'}]},
    fields:[],filter:'',schedule:{type:'manual'},delete_policy:{mode:'none'},batch_size:500,enabled:true,
  }});
});
function detail(){
  return render(<MemoryRouter initialEntries={['/master-sync/'+ID]}><Routes>
    <Route path="/master-sync/:id" element={<MasterSyncDetail/>}/>
    <Route path="/master-sync" element={<div>已返回主数据同步列表</div>}/>
  </Routes></MemoryRouter>);
}
it('shows actual records with CSV link; queue requires confirmation and uses returned IDs',async()=>{
  mock.request.mockImplementation(async(method,path)=>method==='POST'?{run_id:RID,job_id:JOB}:getFixture(method,path));
  detail();
  const button=await screen.findByRole('button',{name:'运行同步'});
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(false));
  expect((await screen.findByRole('link',{name:'下载 CSV（1）'})).getAttribute('href')).toBe(problemsPath(ID,run));
  fireEvent.click(button);
  expect(mock.request.mock.calls.some(([method])=>method==='POST')).toBe(false);
  fireEvent.click(screen.getByRole('button',{name:'确认提交运行'}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('POST','/master-syncs/'+ID+'/run',{body:{full:false}}));
  expect(await screen.findByText('已接受运行请求，尚不代表实际同步完成。')).toBeTruthy();
  expect(await screen.findByRole('link',{name:'任务：'+JOB})).toBeTruthy();
});
it('real backend worker_required produces no accepted-run claim',async()=>{
  mock.request.mockImplementation(async(method,path)=>{if(method==='POST')throw new ApiError({status:409,code:'worker_required',message:'not ready'});return getFixture(method,path);});
  detail();
  const button=await screen.findByRole('button',{name:'运行同步'});
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(button);fireEvent.click(screen.getByRole('button',{name:'确认提交运行'}));
  expect(await screen.findByText('专用执行器当前不可用，未接受此操作。')).toBeTruthy();
  expect(screen.queryByText('已接受运行请求，尚不代表实际同步完成。')).toBeNull();
});
it('worker not declared available keeps real history readable and disables mutations',async()=>{
  mock.worker=false;mock.request.mockImplementation(async(method,path)=>getFixture(method,path));
  detail();expect((await screen.findByRole('button',{name:'运行同步'})) as HTMLButtonElement).toHaveProperty('disabled',true);
  expect(await screen.findByRole('link',{name:'下载 CSV（1）'})).toBeTruthy();
  expect(mock.request.mock.calls.every(([method])=>method==='GET')).toBe(true);
});
it('list has actual route and deployment guard, not fabricated mappings',async()=>{
  mock.worker=false;mock.request.mockImplementation(async(method,path)=>getFixture(method,path));
  render(<MemoryRouter><MasterSync/></MemoryRouter>);
  expect((await screen.findByRole('link',{name:'资产同步'})).getAttribute('href')).toBe('/master-sync/'+ID);
  expect((screen.getByRole('button',{name:'新建手动映射'}) as HTMLButtonElement).disabled).toBe(true);
});
it('edits only the supported current definition, keeps its owner and omits key on PUT',async()=>{
  mock.request.mockImplementation(async(method,path)=>method==='PUT'?{...mapping,name:'新名称'}:getFixture(method,path));
  const saved=vi.fn();
  render(<MappingForm mapping={mapping} onClose={vi.fn()} onSaved={saved}/>);
  const button=await screen.findByRole('button',{name:'保存手动映射'});
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(false));
  fireEvent.change(screen.getByRole('textbox',{name:'映射名称'}),{target:{value:'新名称'}});
  fireEvent.click(button);
  await waitFor(()=>expect(saved).toHaveBeenCalledWith({...mapping,name:'新名称'}));
  expect(mock.request).toHaveBeenCalledWith('PUT','/master-syncs/'+ID,{body:{
    owner_id:ID,name:'新名称',source_dataset_id:DS,object_type:'asset',
    identity:mapping.identity,fields:[],filter:'',schedule:{type:'manual'},
    delete_policy:{mode:'none'},batch_size:500,enabled:true,
  }});
});
it('complete run requires explicit confirmation',async()=>{
  mock.request.mockImplementation(async(method,path)=>method==='POST'?{run_id:RID,job_id:JOB}:method==='DELETE'?undefined:getFixture(method,path));
  detail();
  const full=await screen.findByRole('button',{name:'完整对账运行'});
  await waitFor(()=>expect((full as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(full);
  expect(mock.request.mock.calls.some(([method])=>method==='POST')).toBe(false);
  fireEvent.click(screen.getByRole('button',{name:'确认提交运行'}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('POST','/master-syncs/'+ID+'/run',{body:{full:true}}));
});
it('deletion requires confirmation and leaves the page only after the server accepts',async()=>{
  mock.request.mockImplementation(async(method,path)=>method==='DELETE'?undefined:getFixture(method,path));
  detail();
  const remove=await screen.findByRole('button',{name:'删除映射'});
  await waitFor(()=>expect((remove as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(remove);
  expect(mock.request.mock.calls.some(([method])=>method==='DELETE')).toBe(false);
  fireEvent.click(await screen.findByRole('button',{name:'确认删除映射'}));
  expect(await screen.findByText('已返回主数据同步列表')).toBeTruthy();
  expect(mock.request).toHaveBeenCalledWith('DELETE','/master-syncs/'+ID);
});

const cronMapping:Mapping={...mapping,schedule:{type:'cron',cron:'*/2 * * * *',timezone:'UTC'}};
it('actual cron capability exposes typed schedule and backend interval validation, no guessed success',async()=>{
  mock.cron=true;
  let submit=0;
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='POST'){submit++;throw new ApiError({status:422,code:'schedule_interval_too_short',message:'间隔太短'});}
    return getFixture(method,path);
  });
  const saved=vi.fn();render(<MappingForm onClose={vi.fn()} onSaved={saved}/>);
  const select=await screen.findByRole('combobox',{name:'源文件快照'});
  await within(select).findByRole('option',{name:'raw.assets'});fireEvent.change(select,{target:{value:DS}});
  const identity=screen.getByRole('combobox',{name:'识别映射源字段 1'});
  await within(identity).findByRole('option',{name:'asset_code'});
  fireEvent.change(screen.getByRole('textbox',{name:'映射 key'}),{target:{value:'assets'}});
  fireEvent.change(screen.getByRole('textbox',{name:'映射名称'}),{target:{value:'资产同步'}});
  fireEvent.change(screen.getByRole('textbox',{name:'目标对象 key'}),{target:{value:'asset'}});
  fireEvent.change(screen.getByRole('textbox',{name:'识别映射属性 1'}),{target:{value:'code'}});
  fireEvent.change(identity,{target:{value:'asset_code'}});
  fireEvent.click(screen.getByRole('button',{name:'字段映射移除 1'}));
  fireEvent.change(await screen.findByRole('combobox',{name:'运行方式'}),{target:{value:'cron'}});
  fireEvent.change(screen.getByRole('textbox',{name:'cron 表达式'}),{target:{value:'* * * * *'}});
  fireEvent.change(screen.getByRole('textbox',{name:'调度时区'}),{target:{value:'America/New_York'}});
  expect(screen.getByText(/120 秒/)).toBeTruthy();
  fireEvent.click(screen.getByRole('checkbox',{name:'启用周期调度（保存仅登记计划）'}));
  fireEvent.click(screen.getByRole('button',{name:'保存周期映射'}));
  await waitFor(()=>expect(submit).toBe(1));
  expect(await screen.findByText('计划间隔低于服务端当前最小限制，未保存映射。')).toBeTruthy();
  expect(mock.request).toHaveBeenCalledWith('POST','/master-syncs',{body:{
    key:'assets',name:'资产同步',source_dataset_id:DS,object_type:'asset',
    identity:{mode:'identity',parts:[{property:'code',column:'asset_code'}]},
    fields:[],filter:'',schedule:{type:'cron',cron:'* * * * *',timezone:'America/New_York'},
    delete_policy:{mode:'none'},batch_size:500,enabled:true,
  }});
  expect(saved).not.toHaveBeenCalled();
});
it('cron edit keeps actual owner, original CAS, and requires explicit separate disable',async()=>{
  mock.cron=true;
  const saved=vi.fn();
  const changed={...cronMapping,schedule:{type:'cron' as const,cron:'0 2 * * *',timezone:'UTC'}};
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='PUT')return changed;
    if(method==='GET'&&path==='/master-syncs/'+ID)return cronMapping;
    return getFixture(method,path);
  });
  render(<MappingForm mapping={cronMapping} onClose={vi.fn()} onSaved={saved}/>);
  const button=await screen.findByRole('button',{name:'保存周期映射'});
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(false));
  expect((screen.getByRole('checkbox',{name:'启用周期调度（保存仅登记计划）'}) as HTMLInputElement).disabled).toBe(true);
  expect((within(screen.getByRole('combobox',{name:'运行方式'})).getByRole('option',{name:'手动'}) as HTMLOptionElement).disabled).toBe(true);
  fireEvent.change(screen.getByRole('textbox',{name:'cron 表达式'}),{target:{value:'0 2 * * *'}});
  fireEvent.click(button);
  await waitFor(()=>expect(saved).toHaveBeenCalledWith(changed));
  expect(mock.request).toHaveBeenCalledWith('PUT','/master-syncs/'+ID,{body:{
    owner_id:ID,if_updated_at:NOW,name:'资产同步',source_dataset_id:DS,object_type:'asset',
    identity:cronMapping.identity,fields:[],filter:'',schedule:changed.schedule,
    delete_policy:{mode:'none'},batch_size:500,enabled:true,
  }});
});
it('existing cron still admits explicit manual run when only manual capability is true',async()=>{
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='POST')return {run_id:RID,job_id:JOB};
    if(method==='GET'&&path==='/master-syncs/'+ID)return cronMapping;
    return getFixture(method,path);
  });
  detail();
  const button=await screen.findByRole('button',{name:'运行同步'});
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(false));
  expect((screen.getByRole('button',{name:'编辑周期映射'}) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(button);expect(mock.request.mock.calls.some(([method])=>method==='POST')).toBe(false);
  fireEvent.click(screen.getByRole('button',{name:'确认提交运行'}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('POST','/master-syncs/'+ID+'/run',{body:{full:false}}));
  expect(await screen.findByText('已接受运行请求，尚不代表实际同步完成。')).toBeTruthy();
});
it('without any execution capability preserves complex definition and allows confirmed cron stop',async()=>{
  mock.manual=false;mock.cron=false;mock.worker=true; // generic /me hint must not enable writes
  const complex:Mapping={...cronMapping,fields:[{property:'status',constant:'active'}],filter:'a = 1',
    delete_policy:{mode:'mark',mark:{property:'status',value:'deleted'}}};
  let current=complex;
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='PUT'){current={...complex,enabled:false};return current;}
    if(method==='GET'&&path==='/master-syncs/'+ID)return current;
    return getFixture(method,path);
  });
  detail();
  const stop=await screen.findByRole('button',{name:'停用周期调度'});
  expect((screen.getByRole('button',{name:'运行同步'}) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole('button',{name:'编辑周期映射'}) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(stop);
  expect(mock.request.mock.calls.some(([method])=>method==='PUT')).toBe(false);
  fireEvent.click(screen.getByRole('button',{name:'确认停用周期调度'}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('PUT','/master-syncs/'+ID,{body:{
    owner_id:ID,if_updated_at:NOW,name:'资产同步',source_dataset_id:DS,object_type:'asset',
    identity:complex.identity,fields:complex.fields,filter:complex.filter,schedule:complex.schedule,
    delete_policy:complex.delete_policy,batch_size:500,enabled:false,
  }}));
  await waitFor(()=>expect((stop as HTMLButtonElement).disabled).toBe(true));
});
it('cron deletion forwards exact current CAS, not an unstamped delete',async()=>{
  mock.cron=true;
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='DELETE')return undefined;
    if(method==='GET'&&path==='/master-syncs/'+ID)return cronMapping;
    return getFixture(method,path);
  });
  detail();
  const remove=await screen.findByRole('button',{name:'删除映射'});
  await waitFor(()=>expect((remove as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(remove);
  expect(mock.request.mock.calls.some(([method])=>method==='DELETE')).toBe(false);
  fireEvent.click(await screen.findByRole('button',{name:'确认删除映射'}));
  expect(await screen.findByText('已返回主数据同步列表')).toBeTruthy();
  expect(mock.request).toHaveBeenCalledWith('DELETE','/master-syncs/'+ID+'?if_updated_at='+encodeURIComponent(NOW));
});

it('capability loss after loading an edit refuses to submit without a fresh real capability',async()=>{
  mock.cron=true;
  let capabilityReads=0;
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='GET'&&path==='/master-syncs/capabilities'){
      capabilityReads++;
      return {manual:true,cron:capabilityReads===1,min_interval_seconds:120};
    }
    if(method==='GET'&&path==='/master-syncs/'+ID)return cronMapping;
    return getFixture(method,path);
  });
  const saved=vi.fn();render(<MappingForm mapping={cronMapping} onClose={vi.fn()} onSaved={saved}/>);
  const button=await screen.findByRole('button',{name:'保存周期映射'});
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(button);
  expect(await screen.findByText('主数据同步专用执行器当前不可用，未保存映射。')).toBeTruthy();
  await waitFor(()=>expect((button as HTMLButtonElement).disabled).toBe(true));
  expect(mock.request.mock.calls.some(([method])=>method==='PUT')).toBe(false);
  expect(saved).not.toHaveBeenCalled();
});
it('stop 409 leaves actual enabled status and no accepted disable claim',async()=>{
  mock.manual=false;
  mock.request.mockImplementation(async(method,path)=>{
    if(method==='PUT')throw new ApiError({status:409,code:'master_sync_running',message:'正在运行'});
    if(method==='GET'&&path==='/master-syncs/'+ID)return cronMapping;
    return getFixture(method,path);
  });
  detail();
  fireEvent.click(await screen.findByRole('button',{name:'停用周期调度'}));
  fireEvent.click(screen.getByRole('button',{name:'确认停用周期调度'}));
  await waitFor(()=>expect(mock.request.mock.calls.some(([method])=>method==='PUT')).toBe(true));
  expect(await screen.findByText(/正在运行/)).toBeTruthy();
  expect(screen.getByText('状态：ok · 启用 · 周期配置')).toBeTruthy();
});
