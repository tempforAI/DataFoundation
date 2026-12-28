import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Catalog } from './Catalog';

type Dataset=components['schemas']['DatasetRead'];
type DatasetList=components['schemas']['DatasetList'];
const mock=vi.hoisted(()=>({tier:2,lake:false,request:vi.fn<(method:string,path:string)=>Promise<unknown>>()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.catalog.view'],deployment:{tier:mock.tier,lake_enabled:mock.lake,phase_features:[]},timezone:'Asia/Shanghai'}})}));

const qualities:Dataset['quality_status'][]=[...Array.from({length:21},()=>'warn' as const),'ok','failed','unknown'];
const datasets:Dataset[]=qualities.map((quality,index)=>{
  const name='orders_'+String(index+1).padStart(2,'0');
  return {
    id:'00000000-0000-4000-8000-'+String(index+1).padStart(12,'0'),
    space:'raw',name,full_name:'raw.'+name,label:'合成订单',description:'普通合成目录记录',row_meaning:'每行一笔订单',
    kind:'lake',storage:'file_snapshot',origin:'upload',source:null,primary_key:[],required_filters:[],
    api_only:false,owner:{id:'00000000-0000-4000-8000-000000000101',name:'合成成员'},
    row_estimate:1,large_table:false,freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},
    quality_status:quality,schema_drift:null,upstream_deleted:false,my_actions:['discover','query'],
    created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T00:00:00Z',
  };
});
function respondWith(source:Dataset[]):void{
  mock.request.mockImplementation(async(_method,path)=>{
    if(path==='/catalog/tree?purpose=query'){
      const tree:components['schemas']['TreeOut']={spaces:[]};
      return tree;
    }
    const params=new URLSearchParams(path.split('?')[1]);
    const q=params.get('q')??'',kind=params.get('kind'),space=params.get('space'),quality=params.get('quality_status');
    const rows=source.filter(d=>(!q||d.full_name.includes(q))&&(!kind||d.kind===kind)&&(!space||d.space===space)&&(!quality||d.quality_status===quality));
    const offset=Number(params.get('offset')),limit=Number(params.get('limit'));
    const response:DatasetList={items:rows.slice(offset,offset+limit),total:rows.length};
    return response;
  });
}
beforeEach(()=>{
  mock.tier=2;mock.lake=false;
  mock.request.mockReset();
  respondWith(datasets);
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  expect(mock.request.mock.calls.every(([method,path])=>method==='GET'&&(path==='/catalog/tree?purpose=query'||path.startsWith('/datasets?')))).toBe(true);
  expect(mock.request.mock.calls.filter(([,path])=>path==='/catalog/tree?purpose=query')).toHaveLength(1);
  vi.unstubAllGlobals();
});
function LocationControls():ReactElement{
  const location=useLocation(),navigate=useNavigate();
  return <>
    <output data-testid="catalog-quality-location">{location.search}</output>
    <button onClick={()=>navigate(-1)}>返回质量筛选目录</button>
  </>;
}
function mount(entry:string):void{
  render(<MemoryRouter initialEntries={[entry]}><Catalog/><LocationControls/></MemoryRouter>);
}
function locationParams():Record<string,string>{
  return Object.fromEntries(new URLSearchParams(screen.getByTestId('catalog-quality-location').textContent??''));
}
function rowNames():string[]{
  return screen.getAllByRole('link').map(link=>link.textContent?.split('合成订单')[0]??'');
}
async function chooseQuality(label:string):Promise<void>{
  fireEvent.mouseDown(screen.getByRole('combobox',{name:'数据质量状态'}));
  fireEvent.click(await screen.findByText(label,{selector:'.ant-select-item-option-content'}));
}
function expectLastDatasetRequest(path:string):void{
  expect(mock.request).toHaveBeenLastCalledWith('GET',path,expect.objectContaining({signal:expect.anything()}));
}

it.each([2,3])('shows only the returned quality metadata at tier %s without requiring pipeline management or lake access',async tier=>{
  mock.tier=tier;
  const statuses:Dataset['quality_status'][]=['ok','warn','failed','unknown'];
  const labels=['正常','告警','失败','未知'];
  const samples=statuses.map(status=>{
    const row=datasets.find(d=>d.quality_status===status);
    if(row===undefined)throw new Error('Missing ordinary quality fixture');
    return row;
  });
  respondWith(samples);
  mount('/catalog');
  await screen.findByText(samples[0]?.full_name??'');
  expect(screen.getByRole('combobox',{name:'数据质量状态'})).toBeTruthy();
  expect(screen.getByRole('columnheader',{name:'质量状态'})).toBeTruthy();
  for(const [index,sample] of samples.entries()){
    const row=screen.getByText(sample.full_name).closest('tr');
    if(row===null)throw new Error('Expected a catalog quality row');
    expect(within(row).getByText(labels[index]??'')).toBeTruthy();
  }
  expect(mock.lake).toBe(false);
  expectLastDatasetRequest('/datasets?limit=20&offset=0');
});

it('keeps the original tier-one request and hides quality even when a shared URL contains a quality choice',async()=>{
  mock.tier=1;
  mount('/catalog?q=orders&kind=lake&space=raw&sort=-updated_at&limit=20&offset=20&quality_status=failed&view=compact');
  await screen.findByText('raw.orders_21');
  expect(screen.queryByRole('combobox',{name:'数据质量状态'})).toBeNull();
  expect(screen.queryByRole('columnheader',{name:'质量状态'})).toBeNull();
  expectLastDatasetRequest('/datasets?limit=20&offset=20&q=orders&kind=lake&sort=-updated_at&space=raw');
  expect(locationParams()).toEqual({q:'orders',kind:'lake',space:'raw',sort:'-updated_at',limit:'20',offset:'20',quality_status:'failed',view:'compact'});
});

it('restores the quality URL and preserves the server-filtered page total through paging and history',async()=>{
  mount('/catalog?q=orders&kind=lake&space=raw&sort=-updated_at&limit=20&offset=20&quality_status=warn&view=compact');
  await screen.findByText('raw.orders_21');
  expect(rowNames()).toEqual(['raw.orders_21']);
  expectLastDatasetRequest('/datasets?limit=20&offset=20&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn');
  expect(screen.queryByTitle('3')).toBeNull();
  fireEvent.click(await screen.findByTitle('1'));
  await screen.findByText('raw.orders_01');
  expect(rowNames()).toEqual(datasets.slice(0,20).map(d=>d.full_name));
  expect(locationParams()).toEqual({q:'orders',kind:'lake',space:'raw',sort:'-updated_at',limit:'20',offset:'0',quality_status:'warn',view:'compact'});
  expectLastDatasetRequest('/datasets?limit=20&offset=0&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn');

  fireEvent.click(screen.getByRole('button',{name:'返回质量筛选目录'}));
  await screen.findByText('raw.orders_21');
  expect(rowNames()).toEqual(['raw.orders_21']);
  expect(locationParams()).toEqual({q:'orders',kind:'lake',space:'raw',sort:'-updated_at',limit:'20',offset:'20',quality_status:'warn',view:'compact'});
  expectLastDatasetRequest('/datasets?limit=20&offset=20&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=warn');
});

it('resets only the offset for a new quality choice and removes the optional API field when all qualities are selected',async()=>{
  mount('/catalog?q=orders&kind=lake&space=raw&sort=-updated_at&limit=20&offset=20&view=compact');
  await screen.findByText('raw.orders_21');
  await chooseQuality('失败');
  await screen.findByText('raw.orders_23');
  expect(rowNames()).toEqual(['raw.orders_23']);
  expect(locationParams()).toEqual({q:'orders',kind:'lake',space:'raw',sort:'-updated_at',limit:'20',view:'compact',quality_status:'failed'});
  expectLastDatasetRequest('/datasets?limit=20&offset=0&q=orders&kind=lake&sort=-updated_at&space=raw&quality_status=failed');

  await chooseQuality('全部质量状态');
  await screen.findByText('raw.orders_01');
  expect(rowNames()).toEqual(datasets.slice(0,20).map(d=>d.full_name));
  expect(locationParams()).toEqual({q:'orders',kind:'lake',space:'raw',sort:'-updated_at',limit:'20',view:'compact'});
  expectLastDatasetRequest('/datasets?limit=20&offset=0&q=orders&kind=lake&sort=-updated_at&space=raw');
});

it.each(['quality_status=failed','q=missing&kind=lake&space=raw&quality_status=unknown'])('clears empty %s together with existing filters and restores it on back navigation',async filters=>{
  respondWith(datasets.slice(0,21));
  mount('/catalog?'+filters+'&sort=-updated_at&limit=50&offset=50&view=compact');
  fireEvent.click(await screen.findByRole('button',{name:'清除筛选'}));
  await screen.findByText('raw.orders_01');
  expect(locationParams()).toEqual({sort:'-updated_at',limit:'50',view:'compact'});
  expectLastDatasetRequest('/datasets?limit=50&offset=0&sort=-updated_at');
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();

  fireEvent.click(screen.getByRole('button',{name:'返回质量筛选目录'}));
  await screen.findByRole('button',{name:'清除筛选'});
  const restored=new URLSearchParams(filters+'&sort=-updated_at&limit=50&offset=50&view=compact');
  expect(locationParams()).toEqual(Object.fromEntries(restored));
  const requestQuery=new URLSearchParams(mock.request.mock.calls.at(-1)?.[1].split('?')[1]);
  expect(requestQuery.get('quality_status')).toBe(restored.get('quality_status'));
  expect(requestQuery.get('offset')).toBe('50');
});

it('does not send an unsupported quality query value or treat it as an active filter',async()=>{
  respondWith([]);
  mount('/catalog?quality_status=unavailable&view=compact');
  await screen.findByText('还没有可访问的数据集');
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
  expect(locationParams()).toEqual({quality_status:'unavailable',view:'compact'});
  await waitFor(()=>expectLastDatasetRequest('/datasets?limit=20&offset=0'));
});
