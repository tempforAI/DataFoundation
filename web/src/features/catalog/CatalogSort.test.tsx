import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Catalog } from './Catalog';

type Dataset = components['schemas']['DatasetRead'];
const mock=vi.hoisted(()=>({request:vi.fn<(method:string,path:string)=>Promise<unknown>>()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.catalog.view'],deployment:{tier:1,phase_features:[]},timezone:'Asia/Shanghai'}})}));

const datasets:Dataset[]=Array.from({length:61},(_,index)=>{
  const name='orders_'+String(61-index).padStart(2,'0');
  return {
    id:'00000000-0000-4000-8000-'+String(index+1).padStart(12,'0'),
    space:'raw',name,full_name:'raw.'+name,label:'合成订单',description:'普通合成目录记录',row_meaning:'每行一笔订单',
    kind:'lake',storage:'file_snapshot',origin:'upload',source:null,primary_key:[],required_filters:[],
    api_only:false,owner:{id:'00000000-0000-4000-8000-000000000101',name:'合成成员'},
    row_estimate:1,large_table:false,freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},
    quality_status:'unknown',schema_drift:null,upstream_deleted:false,my_actions:['discover','query'],
    created_at:'2026-12-24T00:00:00Z',updated_at:new Date(Date.UTC(2026,11,24,16,-index)).toISOString(),
  };
});

beforeEach(()=>{
  mock.request.mockReset().mockImplementation(async(_method,path)=>{
    if(path==='/catalog/tree?purpose=query'){
      const tree:components['schemas']['TreeOut']={spaces:[{key:'raw',label:'raw',kind:'lake',datasets:datasets.map(d=>({id:d.id,name:d.name,label:d.label,kind:d.kind,queryable:false,api_only:d.api_only}))}]};
      return tree;
    }
    const params=new URLSearchParams(path.split('?')[1]);
    const rows=params.get('sort')==='-updated_at'?datasets:[...datasets].sort((a,b)=>a.full_name.localeCompare(b.full_name));
    const offset=Number(params.get('offset')),limit=Number(params.get('limit'));
    return {items:rows.slice(offset,offset+limit),total:rows.length};
  });
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  expect(mock.request.mock.calls.every(([method,path])=>method==='GET'&&(path.startsWith('/datasets?')||path==='/catalog/tree?purpose=query'))).toBe(true);
  expect(mock.request.mock.calls.filter(([,path])=>path==='/catalog/tree?purpose=query')).toHaveLength(1);
  vi.unstubAllGlobals();
});

function LocationControls():ReactElement{
  const location=useLocation(),navigate=useNavigate();
  return <>
    <output data-testid="catalog-location">{location.search}</output>
    <button onClick={()=>navigate(-1)}>返回上一目录页</button>
  </>;
}
function mount(entry:string):void{
  render(<MemoryRouter initialEntries={[entry]}><Catalog/><LocationControls/></MemoryRouter>);
}
function locationParams():Record<string,string>{
  return Object.fromEntries(new URLSearchParams(screen.getByTestId('catalog-location').textContent??''));
}
function rowNames():string[]{
  return screen.getAllByRole('link').map(link=>link.textContent?.split('合成订单')[0]??'');
}
async function chooseSort(label:string):Promise<void>{
  fireEvent.mouseDown(screen.getByRole('combobox',{name:'数据集排序'}));
  fireEvent.click(await screen.findByText(label));
}

it('restores the server sort from the URL and keeps returned order through paging and history',async()=>{
  mount('/catalog?q=orders&kind=lake&sort=-updated_at&limit=20&offset=20');
  await screen.findByText('raw.orders_41');
  expect(mock.request).toHaveBeenCalledWith('GET','/datasets?limit=20&offset=20&q=orders&kind=lake&sort=-updated_at',expect.objectContaining({signal:expect.anything()}));
  expect(rowNames()).toEqual(datasets.slice(20,40).map(row=>row.full_name));

  fireEvent.click(await screen.findByTitle('3'));
  await screen.findByText('raw.orders_21');
  expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=20&offset=40&q=orders&kind=lake&sort=-updated_at',expect.objectContaining({signal:expect.anything()}));
  expect(locationParams()).toEqual({q:'orders',kind:'lake',sort:'-updated_at',limit:'20',offset:'40'});
  expect(rowNames()).toEqual(datasets.slice(40,60).map(row=>row.full_name));

  fireEvent.click(screen.getByRole('button',{name:'返回上一目录页'}));
  await screen.findByText('raw.orders_41');
  expect(locationParams()).toEqual({q:'orders',kind:'lake',sort:'-updated_at',limit:'20',offset:'20'});
  expect(rowNames()).toEqual(datasets.slice(20,40).map(row=>row.full_name));
});

it('resets only the offset when changing sort and preserves the default request when restored',async()=>{
  mount('/catalog?q=orders&kind=lake&limit=50&offset=50');
  await screen.findByText('raw.orders_51');
  expect(mock.request).toHaveBeenCalledWith('GET','/datasets?limit=50&offset=50&q=orders&kind=lake',expect.objectContaining({signal:expect.anything()}));

  await chooseSort('最近更新');
  await waitFor(()=>expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=50&offset=0&q=orders&kind=lake&sort=-updated_at',expect.objectContaining({signal:expect.anything()})));
  await screen.findByText('raw.orders_61');
  expect(locationParams()).toEqual({q:'orders',kind:'lake',limit:'50',sort:'-updated_at'});

  fireEvent.click(await screen.findByTitle('2'));
  await waitFor(()=>expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=50&offset=50&q=orders&kind=lake&sort=-updated_at',expect.objectContaining({signal:expect.anything()})));
  await screen.findByText('raw.orders_11');
  expect(locationParams()).toEqual({q:'orders',kind:'lake',limit:'50',sort:'-updated_at',offset:'50'});

  await chooseSort('逻辑名升序');
  await waitFor(()=>expect(mock.request).toHaveBeenLastCalledWith('GET','/datasets?limit=50&offset=0&q=orders&kind=lake',expect.objectContaining({signal:expect.anything()})));
  await screen.findByText('raw.orders_01');
  expect(locationParams()).toEqual({q:'orders',kind:'lake',limit:'50'});
});
