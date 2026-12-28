import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, useLocation } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Catalog } from './Catalog';

type Dataset = components['schemas']['DatasetRead'];
type TreeOut = components['schemas']['TreeOut'];
const mock=vi.hoisted(()=>({request:vi.fn<(method:string,path:string)=>Promise<unknown>>()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.catalog.view'],deployment:{tier:1,phase_features:[]},timezone:'Asia/Shanghai'}})}));

const rows:Dataset[]=Array.from({length:22},(_,index)=>{
  const sales=index<21;
  const space=sales?'sales':'crm';
  const name='orders_'+String(index+1).padStart(2,'0');
  const source={
    id:sales?'00000000-0000-4000-8000-000000000101':'00000000-0000-4000-8000-000000000102',
    name:sales?'合成销售源':'合成客户源',key:space,lifecycle:'enabled' as const,
  };
  return {
    id:'00000000-0000-4000-8000-'+String(index+1).padStart(12,'0'),
    space,name,full_name:space+'.'+name,label:'合成订单',description:'普通合成目录记录',row_meaning:'每行一笔订单',
    kind:'federated',storage:null,origin:'table',source,primary_key:[],required_filters:[],
    api_only:false,owner:{id:'00000000-0000-4000-8000-000000000103',name:'合成成员'},
    row_estimate:1,large_table:false,freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},
    quality_status:'unknown',schema_drift:null,upstream_deleted:false,my_actions:['discover','query'],
    created_at:'2026-12-24T00:00:00Z',updated_at:new Date(Date.UTC(2026,11,24,16,-index)).toISOString(),
  };
});
const tree:TreeOut={spaces:[
  {key:'crm',label:'合成客户源',kind:'source',datasets:rows.filter(d=>d.space==='crm').map(d=>({id:d.id,name:d.name,label:d.label,kind:d.kind,queryable:false,api_only:d.api_only}))},
  {key:'sales',label:'合成销售源',kind:'source',datasets:rows.filter(d=>d.space==='sales').map(d=>({id:d.id,name:d.name,label:d.label,kind:d.kind,queryable:false,api_only:d.api_only}))},
]};

beforeEach(()=>{
  mock.request.mockReset();
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  expect(mock.request.mock.calls.every(([method,path])=>method==='GET'&&(path==='/catalog/tree?purpose=query'||path.startsWith('/datasets?')))).toBe(true);
  vi.unstubAllGlobals();
});
function LocationControl():ReactElement{
  const location=useLocation();
  return <output data-testid="catalog-space-location">{location.search}</output>;
}
function mount(entry:string):void{
  render(<MemoryRouter initialEntries={[entry]}><Catalog/><LocationControl/></MemoryRouter>);
}
function locationParams():Record<string,string>{
  return Object.fromEntries(new URLSearchParams(screen.getByTestId('catalog-space-location').textContent??''));
}
function datasetNames():string[]{
  return screen.getAllByRole('link').map(link=>link.textContent?.split('合成订单')[0]??'');
}

it('restores the visible space from the URL and changes server pages without losing other filters',async()=>{
  mock.request.mockImplementation(async(_method,path)=>{
    if(path==='/catalog/tree?purpose=query')return tree;
    const params=new URLSearchParams(path.split('?')[1]);
    const space=params.get('space'),kind=params.get('kind'),q=params.get('q')??'';
    const filtered=rows.filter(d=>(!space||d.space===space)&&(!kind||d.kind===kind)&&d.full_name.includes(q));
    if(params.get('sort')==='-updated_at')filtered.sort((a,b)=>b.updated_at.localeCompare(a.updated_at));
    else filtered.sort((a,b)=>a.full_name.localeCompare(b.full_name));
    const offset=Number(params.get('offset')),limit=Number(params.get('limit'));
    return {items:filtered.slice(offset,offset+limit),total:filtered.length};
  });
  mount('/catalog?q=orders&kind=federated&sort=-updated_at&limit=20&offset=20&space=sales');
  await screen.findByText('sales.orders_21');
  const nav=within(screen.getByRole('navigation',{name:'数据目录空间'}));
  const sales=await nav.findByRole('button',{name:'合成销售源'});
  const crm=nav.getByRole('button',{name:'合成客户源'});
  const all=nav.getByRole('button',{name:'全部空间'});
  expect(sales.getAttribute('aria-pressed')).toBe('true');
  expect(mock.request).toHaveBeenCalledWith('GET','/catalog/tree?purpose=query',expect.objectContaining({signal:expect.anything()}));
  expect(mock.request).toHaveBeenCalledWith('GET','/datasets?limit=20&offset=20&q=orders&kind=federated&sort=-updated_at&space=sales',expect.objectContaining({signal:expect.anything()}));
  expect(datasetNames()).toEqual(['sales.orders_21']);
  expect(screen.getByRole('link',{name:/sales.orders_21/}).getAttribute('href')).toBe('/datasets/'+rows[20]?.id);

  fireEvent.click(crm);
  await screen.findByText('crm.orders_22');
  expect(crm.getAttribute('aria-pressed')).toBe('true');
  expect(sales.getAttribute('aria-pressed')).toBe('false');
  expect(locationParams()).toEqual({q:'orders',kind:'federated',sort:'-updated_at',limit:'20',space:'crm'});
  expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=20&offset=0&q=orders&kind=federated&sort=-updated_at&space=crm',expect.objectContaining({signal:expect.anything()}));
  expect(datasetNames()).toEqual(['crm.orders_22']);

  fireEvent.click(all);
  await screen.findByText('sales.orders_01');
  expect(all.getAttribute('aria-pressed')).toBe('true');
  expect(locationParams()).toEqual({q:'orders',kind:'federated',sort:'-updated_at',limit:'20'});
  expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=20&offset=0&q=orders&kind=federated&sort=-updated_at',expect.objectContaining({signal:expect.anything()}));
  expect(datasetNames()).toEqual(rows.slice(0,20).map(d=>d.full_name));
  expect(mock.request.mock.calls.filter(([,path])=>path==='/catalog/tree?purpose=query')).toHaveLength(1);
  expect(mock.request.mock.calls.filter(([,path])=>path.startsWith('/datasets?'))).toHaveLength(3);
});

it('keeps the all-spaces option with an empty visible tree and honest empty dataset result',async()=>{
  const emptyTree:TreeOut={spaces:[]};
  mock.request.mockImplementation(async(_method,path)=>path==='/catalog/tree?purpose=query'?emptyTree:{items:[],total:0});
  mount('/catalog');
  await screen.findByText('还没有可访问的空间');
  await screen.findByText('还没有可访问的数据集');
  const nav=within(screen.getByRole('navigation',{name:'数据目录空间'}));
  expect(nav.getAllByRole('button')).toHaveLength(1);
  expect(nav.getByRole('button',{name:'全部空间'}).getAttribute('aria-pressed')).toBe('true');
  expect(mock.request).toHaveBeenCalledTimes(2);
  expect(mock.request).toHaveBeenCalledWith('GET','/catalog/tree?purpose=query',expect.objectContaining({signal:expect.anything()}));
  expect(mock.request).toHaveBeenCalledWith('GET','/datasets?limit=20&offset=0',expect.objectContaining({signal:expect.anything()}));
});
