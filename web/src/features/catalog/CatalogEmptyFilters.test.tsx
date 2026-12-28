import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Catalog } from './Catalog';

type Dataset = components['schemas']['DatasetRead'];
type DatasetList = components['schemas']['DatasetList'];
const mock=vi.hoisted(()=>({request:vi.fn<(method:string,path:string)=>Promise<unknown>>()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.catalog.view'],deployment:{tier:1,phase_features:[]},timezone:'Asia/Shanghai'}})}));

const empty:DatasetList={items:[],total:0};
const tree:components['schemas']['TreeOut']={spaces:[]};
const dataset:Dataset={
  id:'00000000-0000-4000-8000-000000000001',space:'raw',name:'orders',full_name:'raw.orders',
  label:'合成订单',description:'普通合成目录记录',row_meaning:'每行一笔订单',
  kind:'lake',storage:'file_snapshot',origin:'upload',source:null,primary_key:[],required_filters:[],
  api_only:false,owner:{id:'00000000-0000-4000-8000-000000000101',name:'合成成员'},
  row_estimate:1,large_table:false,freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},
  quality_status:'unknown',schema_drift:null,upstream_deleted:false,my_actions:['discover','query'],
  created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T00:00:00Z',
};

beforeEach(()=>{
  mock.request.mockReset().mockImplementation(async(_method,path)=>path==='/catalog/tree?purpose=query'?tree:empty);
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  expect(mock.request.mock.calls.every(([method,path])=>method==='GET'&&(path==='/catalog/tree?purpose=query'||path.startsWith('/datasets?')))).toBe(true);
  vi.unstubAllGlobals();
});

function LocationControls():ReactElement{
  const location=useLocation(),navigate=useNavigate();
  return <>
    <output data-testid="catalog-empty-location">{location.search}</output>
    <button onClick={()=>navigate(-1)}>返回筛选目录</button>
  </>;
}
function mount(entry:string):void{
  render(<MemoryRouter initialEntries={[entry]}><Catalog/><LocationControls/></MemoryRouter>);
}
function locationParams():Record<string,string>{
  return Object.fromEntries(new URLSearchParams(screen.getByTestId('catalog-empty-location').textContent??''));
}

it('clears all empty-result filters in one navigation while retaining sort page size and other URL values',async()=>{
  mock.request.mockImplementation(async(_method,path)=>{
    if(path==='/catalog/tree?purpose=query')return tree;
    const params=new URLSearchParams(path.split('?')[1]);
    return params.has('q')?empty:{items:[dataset],total:1};
  });
  const initial='/catalog?q=missing&kind=lake&space=raw&sort=-updated_at&limit=50&offset=50&view=compact';
  mount(initial);
  fireEvent.click(await screen.findByRole('button',{name:'清除筛选'}));
  await screen.findByText('raw.orders');
  expect(locationParams()).toEqual({sort:'-updated_at',limit:'50',view:'compact'});
  expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=50&offset=0&sort=-updated_at',expect.objectContaining({signal:expect.anything()}));
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
  expect((screen.getByRole('searchbox',{name:'搜索数据集'}) as HTMLInputElement).value).toBe('');
  expect(screen.getByRole('button',{name:'全部空间'}).getAttribute('aria-pressed')).toBe('true');

  fireEvent.click(screen.getByRole('button',{name:'返回筛选目录'}));
  await screen.findByRole('button',{name:'清除筛选'});
  expect(locationParams()).toEqual({q:'missing',kind:'lake',space:'raw',sort:'-updated_at',limit:'50',offset:'50',view:'compact'});
  expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=50&offset=50&q=missing&kind=lake&sort=-updated_at&space=raw',expect.objectContaining({signal:expect.anything()}));
  expect((screen.getByRole('searchbox',{name:'搜索数据集'}) as HTMLInputElement).value).toBe('missing');
  expect(mock.request.mock.calls.filter(([,path])=>path.startsWith('/datasets?'))).toHaveLength(3);
  expect(mock.request.mock.calls.filter(([,path])=>path==='/catalog/tree?purpose=query')).toHaveLength(1);
});

it.each(['q=missing','kind=lake','space=raw'])('offers clearing for a successful zero-match %s filter',async filter=>{
  mount('/catalog?'+filter);
  await screen.findByRole('button',{name:'清除筛选'});
  expect(screen.getByText('没有符合条件的数据集')).toBeTruthy();
});

it('does not offer clearing for the successful empty unfiltered catalog',async()=>{
  mount('/catalog?sort=-updated_at&limit=50&offset=50&view=compact');
  await waitFor(()=>expect(document.querySelector('.ant-spin-spinning')).toBeNull());
  await screen.findByText('还没有可访问的数据集');
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
});

it('waits for a successful response before offering clearing',async()=>{
  const completion:{finish?:(value:DatasetList)=>void}={};
  const pending=new Promise<DatasetList>(resolve=>{completion.finish=resolve;});
  mock.request.mockImplementation(async(_method,path)=>path==='/catalog/tree?purpose=query'?tree:await pending);
  mount('/catalog?q=missing');
  expect(screen.queryByText('没有符合条件的数据集')).toBeNull();
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
  if(completion.finish===undefined)throw new Error('Expected a pending dataset request');
  const resolve=completion.finish;
  await act(async()=>{resolve(empty);await pending;});
  await screen.findByRole('button',{name:'清除筛选'});
});

it('does not offer clearing when the filtered request fails',async()=>{
  mock.request.mockImplementation(async(_method,path)=>{
    if(path==='/catalog/tree?purpose=query')return tree;
    throw new Error('合成请求暂不可用');
  });
  mount('/catalog?q=missing');
  await screen.findByRole('button',{name:/^重\s*试$/});
  expect(screen.queryByText('没有符合条件的数据集')).toBeNull();
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
});

it('does not confuse an empty out-of-range page with zero matches',async()=>{
  mock.request.mockImplementation(async(_method,path)=>path==='/catalog/tree?purpose=query'?tree:{items:[],total:1});
  mount('/catalog?q=orders&limit=20&offset=20');
  await screen.findByText('当前页没有数据集');
  expect(screen.queryByText('没有符合条件的数据集')).toBeNull();
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
  expect(mock.request).toHaveBeenCalledWith('GET','/datasets?limit=20&offset=20&q=orders',expect.objectContaining({signal:expect.anything()}));
});

it('does not offer clearing when the filtered page contains returned datasets',async()=>{
  mock.request.mockImplementation(async(_method,path)=>path==='/catalog/tree?purpose=query'?tree:{items:[dataset],total:1});
  mount('/catalog?q=orders');
  await screen.findByText('raw.orders');
  expect(screen.queryByRole('button',{name:'清除筛选'})).toBeNull();
});
