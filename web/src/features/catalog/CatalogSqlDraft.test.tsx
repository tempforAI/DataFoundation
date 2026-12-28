import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, RouterProvider, Routes, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { RequestOptions } from '../../api/client';
import type { components } from '../../api/schema';
import { App } from '../../app/App';
import { createAppRouter } from '../../app/router';
import type { Me } from '../../app/session';
import { SessionProvider, useSession } from '../../app/session';
import type * as DraftModule from '../../shared/draftStore';
import { saveDraft, takeDraft } from '../../shared/draftStore';
import { Console } from '../sql/Console';
import { Catalog } from './Catalog';

type Dataset=components['schemas']['DatasetRead'];
const fake=vi.hoisted(()=>({
  me:undefined as Me|undefined,
  rows:[] as Dataset[],
  request:vi.fn<(method:string,path:string,options?:RequestOptions)=>Promise<unknown>>(),
  takeDraft:vi.fn<(tenant:string,user:string,editor:'sql'|'semantic')=>string|null>(),
}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:fake.request}));
vi.mock('../../shared/draftStore',async()=>{
  const original=await vi.importActual<typeof DraftModule>('../../shared/draftStore');
  return {...original,takeDraft:fake.takeDraft.mockImplementation(original.takeDraft)};
});
function member():Me{
  return {
    user:{id:'draft-user',name:'合成成员',email:'draft@example.invalid',identity:'member'},
    tenant:{id:'draft-tenant',name:'合成机构'},
    features:['df.catalog.view','df.sql.use'],
    deployment:{mode:'single',tier:1,worker:false,phase_features:[],lake_enabled:false,push_enabled:false,proxy_enabled:false},
    ai:{enabled:false,provider:'fake'},timezone:'UTC',week_start:'monday',
    limits:{sql:{max_rows:10000,timeout_seconds:30},web:{max_rows:10000,timeout_seconds:30},export:{max_rows:1000000,timeout_seconds:300}},
    zens:{web_url:''},session:{expires_at:'2099-01-01T00:00:00Z',idle_timeout_seconds:1800},
    versions:{app:'0.1.0'},notices:[],
  };
}
function dataset():Dataset{
  return {
    id:'00000000-0000-4000-8000-000000000001',space:'raw',name:'orders',full_name:'raw.orders',
    label:'合成订单',description:'普通测试目录记录',row_meaning:'每行一笔合成订单',kind:'lake',storage:'file_snapshot',origin:'upload',
    source:null,primary_key:[],required_filters:[],api_only:false,
    owner:{id:'00000000-0000-4000-8000-000000000002',name:'合成成员'},row_estimate:1,large_table:false,
    freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},quality_status:'unknown',schema_drift:null,upstream_deleted:false,
    my_actions:['discover','query'],created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T00:00:00Z',
  };
}
function allowed(path:string):boolean{
  return path==='/me'||path==='/jobs?mine=true&status=running&limit=1'||path==='/notifications?unread=true&limit=1'||
    path==='/catalog/tree?purpose=query'||path==='/datasets?limit=20&offset=0'||
    path==='/me/permissions?limit=50&offset=0&q='||path==='/queries/history?limit=100';
}
beforeEach(()=>{
  fake.me=member();fake.rows=[dataset()];fake.request.mockReset();
  for(const [tenant,user] of [['draft-tenant','draft-user'],['second-tenant','draft-user'],['draft-tenant','second-user']]){
    takeDraft(tenant??'',user??'','sql');
  }
  fake.takeDraft.mockClear();
  fake.request.mockImplementation(async(method,path)=>{
    if(method!=='GET'||!allowed(path))throw new Error('Only the existing read-only page requests are allowed');
    if(path==='/me')return fake.me;
    if(path.startsWith('/jobs?'))return {items:[],total:0};
    if(path.startsWith('/notifications?'))return {items:[],total:0,unread_count:0};
    if(path==='/catalog/tree?purpose=query')return {spaces:[]};
    if(path.startsWith('/datasets?')){const body:components['schemas']['DatasetList']={items:fake.rows,total:fake.rows.length};return body;}
    if(path.startsWith('/me/permissions?'))return {features:[],attributes:[],datasets:{items:[],total:0}};
    return {items:[],total:0};
  });
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  expect(fake.request.mock.calls.length).toBeGreaterThan(0);
  expect(fake.request.mock.calls.every(([method,path])=>method==='GET'&&allowed(path))).toBe(true);
  expect(fake.request.mock.calls.filter(([method])=>method==='POST')).toHaveLength(0);
  vi.unstubAllGlobals();
});
function Tools():ReactElement{
  const navigate=useNavigate(),location=useLocation();
  const {me,refresh}=useSession();
  return <>
    <output data-testid="draft-route">{location.pathname+location.search}</output>
    <output data-testid="draft-identity">{me.tenant.id+'|'+me.user.id+'|'+String(me.features.includes('df.sql.use'))}</output>
    <button onClick={()=>{void navigate('/catalog');}}>前往测试目录</button>
    <button onClick={()=>{void navigate('/sql');}}>前往测试控制台</button>
    <button onClick={()=>{void navigate(-1);}}>测试后退</button>
    <button onClick={()=>{void navigate(1);}}>测试前进</button>
    <button onClick={()=>{void refresh();}}>刷新测试会话</button>
  </>;
}
function SqlPage():ReactElement{
  const {me}=useSession();
  return me.features.includes('df.sql.use')?<Console/>:<p>当前会话未开通控制台</p>;
}
function mount(entry:string):ReturnType<typeof render>{
  return render(<MemoryRouter initialEntries={[entry]}><Routes><Route path="/" element={<App/>}>
    <Route path="catalog" element={<><Tools/><Catalog/></>}/>
    <Route path="sql" element={<><Tools/><SqlPage/></>}/>
  </Route></Routes></MemoryRouter>);
}
function sql():string{return (screen.getByLabelText('SQL') as HTMLTextAreaElement).value;}
async function expectSql(value:string):Promise<void>{
  await screen.findByLabelText('SQL');
  await waitFor(()=>expect(sql()).toBe(value));
}
function chooseTab(index:number):void{
  const tab=screen.getAllByRole('tab')[index-1];
  if(tab===undefined)throw new Error('Missing ordinary editor tab');
  expect(tab.textContent).toContain('查询 '+String(index));
  fireEvent.click(tab);
}
function go(label:string):void{fireEvent.click(screen.getByRole('button',{name:label}));}

it('creates only the fixed visible-dataset draft on a real click and never auto-runs it',async()=>{
  const previous=window.location.pathname+window.location.search+window.location.hash;
  window.history.replaceState(null,'','/app/catalog');
  const router=createAppRouter();
  const page=render(<RouterProvider router={router}/>);
  try {
    const open=await screen.findByRole('button',{name:'在 SQL 控制台打开'});
    expect(fake.takeDraft).not.toHaveBeenCalled();
    expect(screen.queryByLabelText('SQL')).toBeNull();
    expect(fake.request.mock.calls.some(([,path])=>path.startsWith('/queries/'))).toBe(false);
    fireEvent.click(open);
    await expectSql('SELECT * FROM "raw"."orders" LIMIT 100;');
    expect(window.location.pathname+window.location.search).toBe('/app/sql');
    expect(screen.getAllByRole('tab')).toHaveLength(1);
    expect(fake.takeDraft).toHaveBeenCalledTimes(1);
    expect(fake.takeDraft).toHaveBeenCalledWith('draft-tenant','draft-user','sql');
    expect(screen.getByText('运行查询后，结果将显示在这里')).toBeTruthy();
  } finally {
    page.unmount();
    router.dispose();
    window.history.replaceState(null,'',previous);
  }
});

it('quotes both valid logical identifier parts for an ordinary reserved-word name',async()=>{
  fake.rows=[{...dataset(),space:'group',name:'order',full_name:'group.order'}];
  mount('/catalog');
  fireEvent.click(await screen.findByRole('button',{name:'在 SQL 控制台打开'}));
  await expectSql('SELECT * FROM "group"."order" LIMIT 100;');
  expect(screen.getAllByRole('tab')).toHaveLength(1);
});

it('preserves two unsaved editors, their order and active tab across catalog navigation and back/forward without replay',async()=>{
  saveDraft('draft-tenant','draft-user','sql',JSON.stringify(['SELECT 11;','SELECT 22;']));
  mount('/sql');
  await expectSql('SELECT 11;');
  chooseTab(2);
  await expectSql('SELECT 22;');
  fireEvent.change(screen.getByLabelText('SQL'),{target:{value:'SELECT 23;'}});
  go('前往测试目录');
  fireEvent.click(await screen.findByRole('button',{name:'在 SQL 控制台打开'}));
  await expectSql('SELECT * FROM "raw"."orders" LIMIT 100;');
  expect(screen.getAllByRole('tab')).toHaveLength(3);
  chooseTab(1);await expectSql('SELECT 11;');
  chooseTab(2);await expectSql('SELECT 23;');
  go('测试后退');
  await screen.findByRole('button',{name:'在 SQL 控制台打开'});
  go('测试前进');
  await expectSql('SELECT 23;');
  expect(screen.getAllByRole('tab')).toHaveLength(3);
  expect(fake.takeDraft).toHaveBeenCalledTimes(1);
});

it('does not consume SSO text while browsing and restores every old editor before appending a clicked dataset',async()=>{
  saveDraft('draft-tenant','draft-user','sql',JSON.stringify(['SELECT 41;','SELECT 42;']));
  mount('/catalog');
  const open=await screen.findByRole('button',{name:'在 SQL 控制台打开'});
  expect(fake.takeDraft).not.toHaveBeenCalled();
  fireEvent.click(open);
  await expectSql('SELECT * FROM "raw"."orders" LIMIT 100;');
  expect(screen.getAllByRole('tab')).toHaveLength(3);
  chooseTab(1);await expectSql('SELECT 41;');
  chooseTab(2);await expectSql('SELECT 42;');
  expect(fake.takeDraft).toHaveBeenCalledTimes(1);
});

it('keeps an initialized ten-tab workspace unchanged and stays in the catalog when there is no room',async()=>{
  const old=Array.from({length:10},(_,index)=>'SELECT '+String(index+1)+';');
  saveDraft('draft-tenant','draft-user','sql',JSON.stringify(old));
  mount('/sql');
  await expectSql(old[0]??'');
  go('前往测试目录');
  fireEvent.click(await screen.findByRole('button',{name:'在 SQL 控制台打开'}));
  await screen.findByText('最多可打开 10 个查询标签。');
  expect(screen.getByTestId('draft-route').textContent).toBe('/catalog');
  expect(screen.queryByLabelText('SQL')).toBeNull();
  go('前往测试控制台');
  await expectSql(old[0]??'');
  expect(screen.getAllByRole('tab')).toHaveLength(10);
  for(const [index,value] of old.entries()){chooseTab(index+1);await expectSql(value);}
  expect(fake.takeDraft).toHaveBeenCalledTimes(1);
});

it('restores ten SSO editors only after entering the console and shows the limit without replacing any of them',async()=>{
  const old=Array.from({length:10},(_,index)=>'SELECT '+String(index+31)+';');
  saveDraft('draft-tenant','draft-user','sql',JSON.stringify(old));
  mount('/catalog');
  const open=await screen.findByRole('button',{name:'在 SQL 控制台打开'});
  expect(fake.takeDraft).not.toHaveBeenCalled();
  fireEvent.click(open);
  await expectSql(old[0]??'');
  expect(screen.getByTestId('draft-route').textContent).toBe('/sql');
  expect(await screen.findByText('最多可打开 10 个查询标签。')).toBeTruthy();
  expect(screen.getAllByRole('tab')).toHaveLength(10);
  for(const [index,value] of old.entries()){chooseTab(index+1);await expectSql(value);}
  expect(fake.takeDraft).toHaveBeenCalledTimes(1);
});

it('does not persist the in-memory workspace when the actual App instance is remounted',async()=>{
  const first=mount('/sql');
  await expectSql('');
  fireEvent.change(screen.getByLabelText('SQL'),{target:{value:'SELECT 77;'}});
  first.unmount();
  mount('/sql');
  await expectSql('');
  expect(screen.getAllByRole('tab')).toHaveLength(1);
  expect(fake.takeDraft).toHaveBeenCalledTimes(2);
});

it('preserves the original bare Console restore and edit path without a workspace provider',async()=>{
  saveDraft('draft-tenant','draft-user','sql',JSON.stringify(['SELECT 81;','SELECT 82;']));
  render(<SessionProvider><Console/></SessionProvider>);
  await expectSql('SELECT 81;');
  expect(screen.getAllByRole('tab')).toHaveLength(2);
  chooseTab(2);await expectSql('SELECT 82;');
  fireEvent.change(screen.getByLabelText('SQL'),{target:{value:'SELECT 83;'}});
  await expectSql('SELECT 83;');
  expect(fake.takeDraft).toHaveBeenCalledTimes(1);
  expect(fake.takeDraft).toHaveBeenCalledWith('draft-tenant','draft-user','sql');
});

it.each(['tenant','user','feature'] as const)('destroys old editor memory when the actual session %s scope changes',async scope=>{
  const original=member();
  mount('/sql');
  await expectSql('');
  fireEvent.change(screen.getByLabelText('SQL'),{target:{value:'SELECT 99;'}});
  fake.me=scope==='tenant'?{...original,tenant:{id:'second-tenant',name:'第二合成机构'}}:
    scope==='user'?{...original,user:{...original.user,id:'second-user',name:'第二合成成员'}}:
    {...original,features:['df.catalog.view']};
  go('刷新测试会话');
  const expected=fake.me.tenant.id+'|'+fake.me.user.id+'|'+String(fake.me.features.includes('df.sql.use'));
  await waitFor(()=>expect(screen.getByTestId('draft-identity').textContent).toBe(expected));
  if(scope==='feature')expect(await screen.findByText('当前会话未开通控制台')).toBeTruthy();
  else await expectSql('');
  fake.me=original;
  go('刷新测试会话');
  await waitFor(()=>expect(screen.getByTestId('draft-identity').textContent).toBe('draft-tenant|draft-user|true'));
  await expectSql('');
  expect(screen.getAllByRole('tab')).toHaveLength(1);
});

it.each(['feature','query','api-only','identifier','full-name'] as const)('does not offer an SQL draft for an unsupported returned %s row or session',async restriction=>{
  const row=dataset();
  if(restriction==='feature')fake.me={...member(),features:['df.catalog.view']};
  if(restriction==='query')row.my_actions=['discover'];
  if(restriction==='api-only'){row.kind='api';row.storage=null;row.origin='endpoint';row.api_only=true;}
  if(restriction==='identifier'){row.space='Raw';row.full_name='Raw.orders';}
  if(restriction==='full-name')row.full_name='raw.other_orders';
  fake.rows=[row];
  mount('/catalog');
  await screen.findByText(row.full_name);
  expect(screen.queryByRole('button',{name:'在 SQL 控制台打开'})).toBeNull();
  expect(fake.takeDraft).not.toHaveBeenCalled();
});
