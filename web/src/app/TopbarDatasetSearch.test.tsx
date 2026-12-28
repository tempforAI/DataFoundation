import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, RouterProvider, Routes, useLocation } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../api/client';
import type { RequestOptions } from '../api/client';
import type { components } from '../api/schema';
import { App } from './App';
import { createAppRouter } from './router';
import type { Me } from './session';
import { useSession } from './session';

type SearchOut=components['schemas']['SearchOut'];
type SearchItem=components['schemas']['SearchItem'];
type Dataset=components['schemas']['DatasetDetail'];
const fake=vi.hoisted(()=>({
  me:undefined as Me|undefined,
  rows:[] as SearchItem[],
  request:vi.fn<(method:string,path:string,options?:RequestOptions)=>Promise<unknown>>(),
  search:vi.fn<(word:string,signal?:AbortSignal)=>Promise<SearchOut>>(),
}));
vi.mock('../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../api/client'),request:fake.request}));
function member():Me {
  return {
    user:{id:'preview-user',name:'合成成员',email:'preview@example.invalid',identity:'member'},
    tenant:{id:'preview-tenant',name:'合成机构'},features:['df.catalog.view'],
    deployment:{mode:'single',tier:1,worker:false,phase_features:[],lake_enabled:false,push_enabled:false,proxy_enabled:false},
    ai:{enabled:false,provider:'fake'},timezone:'UTC',week_start:'monday',
    limits:{sql:{max_rows:10000,timeout_seconds:30},web:{max_rows:10000,timeout_seconds:30},export:{max_rows:1000000,timeout_seconds:300}},
    zens:{web_url:''},session:{expires_at:'2099-01-01T00:00:00Z',idle_timeout_seconds:1800},
    versions:{app:'0.1.0'},notices:[],
  };
}
function item(index=1,label='合成订单'):SearchItem {
  return {kind:'dataset',id:'00000000-0000-4000-8000-'+String(index).padStart(12,'0'),name:index===1?'raw.orders':'raw.orders_'+String(index),label,description:'仅合成说明 '+String(index),score:1};
}
function dataset():Dataset {
  return {
    id:item().id,space:'raw',name:'orders',full_name:'raw.orders',label:'合成订单',description:'仅合成说明 1',row_meaning:'每行一笔合成记录',
    kind:'lake',storage:'file_snapshot',origin:'upload',source:null,primary_key:[],required_filters:[],api_only:false,
    owner:{id:'00000000-0000-4000-8000-000000000099',name:'合成成员'},row_estimate:1,large_table:false,
    freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},quality_status:'unknown',schema_drift:null,upstream_deleted:false,
    my_actions:['discover'],created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T00:00:00Z',columns:[],policy_version:null,source_config_version:null,
  };
}
function allowed(path:string):boolean {
  if(path.startsWith('/catalog/search?')){
    const params=new URLSearchParams(path.slice(path.indexOf('?')+1)),word=params.get('q')??'';
    return params.size===3&&params.get('kinds')==='dataset'&&params.get('limit')==='5'&&word.trim()!==''&&Array.from(word).length<=200;
  }
  return path==='/me'||path==='/jobs?mine=true&status=running&limit=1'||path==='/notifications?unread=true&limit=1'||
    path==='/catalog/tree?purpose=query'||path==='/datasets?limit=20&offset=0'||path==='/datasets/'+item().id;
}
beforeEach(()=>{
  fake.me=member();fake.rows=[item()];fake.request.mockReset();fake.search.mockReset();
  fake.search.mockImplementation(async()=>({items:fake.rows,total:fake.rows.length}));
  fake.request.mockImplementation(async(method,path,options)=>{
    if(method!=='GET'||!allowed(path))throw new Error('Only the existing ordinary page GET requests are allowed');
    if(path==='/me')return fake.me;
    if(path.startsWith('/jobs?'))return {items:[],total:0};
    if(path.startsWith('/notifications?'))return {items:[],total:0,unread_count:0};
    if(path==='/catalog/tree?purpose=query')return {spaces:[]};
    if(path.startsWith('/datasets?'))return {items:[],total:0};
    if(path==='/datasets/'+item().id)return dataset();
    const params=new URLSearchParams(path.slice(path.indexOf('?')+1));
    return fake.search(params.get('q')??'',options?.signal);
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
function Tools():ReactElement {
  const {me,refresh}=useSession(),location=useLocation();
  return <>
    <output data-testid="preview-route">{location.pathname+location.search}</output>
    <output data-testid="preview-identity">{me.tenant.id+'|'+me.user.id+'|'+String(me.features.includes('df.catalog.view'))}</output>
    <button onClick={()=>{void refresh();}}>刷新合成会话</button>
  </>;
}
function mount():ReturnType<typeof render> {
  return render(<MemoryRouter initialEntries={['/start']}><Routes><Route path="/" element={<App/>}>
    <Route path="start" element={<Tools/>}/><Route path="catalog" element={<Tools/>}/><Route path="datasets/:id" element={<Tools/>}/>
  </Route></Routes></MemoryRouter>);
}
function searches():typeof fake.request.mock.calls {
  return fake.request.mock.calls.filter(([,path])=>path.startsWith('/catalog/search?'));
}
function deferred():{promise:Promise<SearchOut>;finish:(value:SearchOut)=>void} {
  let resolve:(value:SearchOut)=>void=()=>{throw new Error('Deferred search is not initialized');};
  const promise=new Promise<SearchOut>(done=>{resolve=done;});
  return {promise,finish:value=>resolve(value)};
}
async function debounce():Promise<void> {
  await act(async()=>{await new Promise<void>(done=>window.setTimeout(done,320));});
}
function enter(input:HTMLElement):void {
  fireEvent.keyDown(input,{key:'Enter',code:'Enter',keyCode:13,charCode:13});
}

it('previews five actual visible dataset names and descriptions, then opens the real returned detail route on click',async()=>{
  fake.rows=Array.from({length:5},(_,index)=>item(index+1,'合成订单 '+String(index+1)));
  const previous=window.location.pathname+window.location.search+window.location.hash;
  window.history.replaceState(null,'','/app/catalog');
  const router=createAppRouter(),page=render(<RouterProvider router={router}/>);
  try {
    const input=await screen.findByLabelText('全局搜索');
    fireEvent.change(input,{target:{value:'订单'}});
    expect(searches()).toHaveLength(0);
    const list=await screen.findByRole('list',{name:'数据集搜索预览'});
    const links=within(list).getAllByRole('link');
    expect(links).toHaveLength(5);
    expect(list.textContent).toContain('合成订单 1');
    expect(list.textContent).toContain('raw.orders');
    expect(list.textContent).toContain('仅合成说明 1');
    expect(searches()).toHaveLength(1);
    expect(fake.search).toHaveBeenCalledWith('订单',expect.any(AbortSignal));
    const link=links[0];
    if(link===undefined)throw new Error('Missing ordinary dataset preview link');
    fireEvent.blur(input,{relatedTarget:link});
    expect(screen.getByRole('list',{name:'数据集搜索预览'})).toBeTruthy();
    fireEvent.click(link);
    await screen.findByRole('heading',{name:'raw.orders'});
    expect(window.location.pathname).toBe('/app/datasets/'+item().id);
    expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
    expect(fake.request.mock.calls.some(([,path])=>path.startsWith('/queries'))).toBe(false);
  } finally {
    page.unmount();router.dispose();window.history.replaceState(null,'',previous);
  }
});

it('keeps ordinary Enter navigation to the catalog with the unchanged keyword',async()=>{
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'销售 说明'}});
  enter(input);
  await waitFor(()=>expect(screen.getByTestId('preview-route').textContent).toBe('/catalog?q='+encodeURIComponent('销售 说明')));
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
});

it('debounces rapid ordinary typing and requests only the final dataset keyword',async()=>{
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'销'}});
  fireEvent.change(input,{target:{value:'销售'}});
  fireEvent.change(input,{target:{value:'销售 说明'}});
  expect(searches()).toHaveLength(0);
  await screen.findByRole('list',{name:'数据集搜索预览'});
  expect(searches()).toHaveLength(1);
  expect(fake.search).toHaveBeenCalledWith('销售 说明',expect.any(AbortSignal));
});

it('aborts an outdated request and never displays its late response for a newer word',async()=>{
  const old=deferred();fake.search.mockImplementationOnce(()=>old.promise);
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'旧词'}});
  await screen.findByText('正在搜索数据集');
  const signal=searches()[0]?.[2]?.signal;
  expect(signal?.aborted).toBe(false);
  fake.rows=[item(1,'当前结果')];
  fireEvent.change(input,{target:{value:'新词'}});
  expect(signal?.aborted).toBe(true);
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
  await screen.findByRole('link',{name:/当前结果/});
  await act(async()=>{old.finish({items:[item(2,'已过时结果')],total:1});});
  expect(screen.queryByText('已过时结果')).toBeNull();
  expect(screen.getByRole('link',{name:/当前结果/})).toBeTruthy();
});

it('does not request blank or overlong words and applies the existing 200 Unicode-code-point limit without truncation',async()=>{
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'   '}});
  await debounce();expect(searches()).toHaveLength(0);
  fireEvent.change(input,{target:{value:'字'.repeat(201)}});
  expect(await screen.findByText('关键词最多200字')).toBeTruthy();
  enter(input);
  await debounce();expect(searches()).toHaveLength(0);
  expect(screen.getByTestId('preview-route').textContent).toBe('/start');
  const padded='字'.repeat(200)+' ';
  fireEvent.change(input,{target:{value:padded}});
  expect(await screen.findByText('关键词最多200字')).toBeTruthy();
  enter(input);
  await debounce();expect(searches()).toHaveLength(0);
  expect(screen.getByTestId('preview-route').textContent).toBe('/start');
  const boundary='😀'.repeat(200);
  fireEvent.change(input,{target:{value:boundary}});
  await screen.findByRole('list',{name:'数据集搜索预览'});
  expect(fake.search).toHaveBeenCalledWith(boundary,expect.any(AbortSignal));
  expect(searches()).toHaveLength(1);
});

it('offers keyboard focus through result links and Escape dismisses the preview without navigating',async()=>{
  fake.rows=[item(1,'第一数据集'),item(2,'第二数据集')];
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'数据'}});
  const list=await screen.findByRole('list',{name:'数据集搜索预览'});
  const links=within(list).getAllByRole('link');
  fireEvent.keyDown(input,{key:'ArrowDown'});
  expect(document.activeElement).toBe(links[0]);
  fireEvent.keyDown(links[0]??list,{key:'ArrowDown'});
  expect(document.activeElement).toBe(links[1]);
  fireEvent.keyDown(links[1]??list,{key:'ArrowUp'});
  expect(document.activeElement).toBe(links[0]);
  fireEvent.keyDown(links[0]??list,{key:'Escape'});
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
  expect(document.activeElement).toBe(input);
  expect(screen.getByTestId('preview-route').textContent).toBe('/start');
});

it('distinguishes loading and cancels a cleared word without exposing the old result',async()=>{
  const old=deferred();fake.search.mockImplementationOnce(()=>old.promise);
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'等待'}});
  expect(await screen.findByText('正在搜索数据集')).toBeTruthy();
  const signal=searches()[0]?.[2]?.signal;
  fireEvent.change(input,{target:{value:''}});
  expect(signal?.aborted).toBe(true);
  expect(screen.queryByText('正在搜索数据集')).toBeNull();
  await act(async()=>{old.finish({items:[item(1,'已清空结果')],total:1});});
  await debounce();
  expect(screen.queryByText('已清空结果')).toBeNull();
  expect(searches()).toHaveLength(1);
});

it('shows a distinct empty state from the existing lawful empty search response',async()=>{
  fake.rows=[];mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'没有匹配'}});
  expect(await screen.findByText('没有匹配的可见数据集')).toBeTruthy();
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
});

it('shows a distinct read failure and does not fabricate dataset results',async()=>{
  fake.search.mockRejectedValueOnce(new Error('Ordinary synthetic read failure'));
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'普通失败'}});
  expect(await screen.findByText('暂时无法搜索数据集，请修改关键词后重试。')).toBeTruthy();
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
  expect(searches()).toHaveLength(1);
});

it('does not render a search field or send a search request without the existing catalog feature',async()=>{
  fake.me={...member(),features:[]};mount();
  await screen.findByTestId('preview-identity');
  expect(screen.queryByLabelText('全局搜索')).toBeNull();
  await debounce();expect(searches()).toHaveLength(0);
});

it.each(['tenant','user','feature'] as const)('destroys old input and pending results on an actual session %s change',async scope=>{
  const old=deferred();fake.search.mockImplementationOnce(()=>old.promise);
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'旧会话'}});
  await screen.findByText('正在搜索数据集');
  const signal=searches()[0]?.[2]?.signal,original=member();
  fake.me=scope==='tenant'?{...original,tenant:{id:'second-tenant',name:'第二机构'}}:
    scope==='user'?{...original,user:{...original.user,id:'second-user',name:'第二成员'}}:{...original,features:[]};
  fireEvent.click(screen.getByRole('button',{name:'刷新合成会话'}));
  const identity=fake.me.tenant.id+'|'+fake.me.user.id+'|'+String(fake.me.features.includes('df.catalog.view'));
  await waitFor(()=>expect(screen.getByTestId('preview-identity').textContent).toBe(identity));
  expect(signal?.aborted).toBe(true);
  const currentInput=screen.queryByLabelText('全局搜索');
  if(scope==='feature')expect(currentInput).toBeNull();
  else expect((currentInput as HTMLInputElement).value).toBe('');
  await act(async()=>{old.finish({items:[item(1,'旧会话不应出现')],total:1});});
  await debounce();
  expect(screen.queryByText('旧会话不应出现')).toBeNull();
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
  expect(searches()).toHaveLength(1);
});

it('keeps the search text and result memory out of a new App instance',async()=>{
  const page=mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'临时输入'}});
  await screen.findByRole('list',{name:'数据集搜索预览'});
  page.unmount();mount();
  const currentInput=await screen.findByLabelText('全局搜索');
  expect((currentInput as HTMLInputElement).value).toBe('');
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
  await debounce();expect(searches()).toHaveLength(1);
});

it('reopens the same pending word after Escape and ignores the earlier canceled response',async()=>{
  const earlier=deferred();fake.search.mockImplementationOnce(()=>earlier.promise);
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'订单'}});
  await screen.findByText('正在搜索数据集');
  const oldSignal=searches()[0]?.[2]?.signal;
  fireEvent.keyDown(input,{key:'Escape'});
  expect(oldSignal?.aborted).toBe(true);
  expect(screen.queryByText('正在搜索数据集')).toBeNull();
  fake.rows=[item(1,'本次匹配')];
  fireEvent.keyDown(input,{key:'ArrowDown'});
  await screen.findByRole('link',{name:/本次匹配/});
  await act(async()=>{earlier.finish({items:[item(1,'上次匹配')],total:1});});
  expect(screen.queryByText('上次匹配')).toBeNull();
  expect(searches()).toHaveLength(2);
  expect(screen.getByTestId('preview-route').textContent).toBe('/start');
});

it('clears through the actual search clear button without navigating away from the current page',async()=>{
  mount();const input=await screen.findByLabelText('全局搜索');
  fireEvent.change(input,{target:{value:'订单'}});
  await screen.findByRole('list',{name:'数据集搜索预览'});
  const top=screen.getByRole('search',{name:'数据集全局搜索'});
  fireEvent.click(within(top).getByRole('button',{name:/clear|清除/i}));
  await waitFor(()=>expect((input as HTMLInputElement).value).toBe(''));
  expect(screen.getByTestId('preview-route').textContent).toBe('/start');
  expect(screen.queryByRole('list',{name:'数据集搜索预览'})).toBeNull();
  await debounce();
  expect(searches()).toHaveLength(1);
});
