import { cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { Catalog } from './Catalog';

type Dataset = components['schemas']['DatasetRead'];
const mock=vi.hoisted(()=>({request:vi.fn()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.catalog.view'],deployment:{tier:1,phase_features:[]},timezone:'Asia/Shanghai'}})}));

const preview='设备台'.repeat(26)+'📦货';
const stored:Dataset={
  id:'00000000-0000-0000-0000-000000000001',space:'raw',name:'orders',full_name:'raw.orders',
  label:'订单文件',description:preview+'后续说明',row_meaning:'每行一笔订单',
  kind:'lake',storage:'file_snapshot',origin:'upload',source:null,primary_key:[],required_filters:[],
  api_only:false,owner:{id:'00000000-0000-0000-0000-000000000011',name:'合成成员'},
  row_estimate:20,large_table:false,freshness:{last_loaded_at:'2026-12-24T16:01:02Z',last_snapshot_id:null,stale:false},
  quality_status:'unknown',schema_drift:null,upstream_deleted:false,my_actions:['discover','query'],
  created_at:'2026-12-24T15:00:00Z',updated_at:'2026-12-24T15:00:00Z',
};
const noLoaded:Dataset={
  ...stored,id:'00000000-0000-0000-0000-000000000002',name:'orders_new',full_name:'raw.orders_new',
  label:'留存档案',description:'留存档案说明',freshness:{last_loaded_at:null,last_snapshot_id:null,stale:false},
};
const direct:Dataset={
  ...stored,id:'00000000-0000-0000-0000-000000000003',space:'crm',name:'orders_archived',full_name:'crm.orders_archived',
  label:'历史订单表',description:'已登记的直连订单表',kind:'federated',storage:null,origin:'table',
  source:{id:'00000000-0000-0000-0000-000000000021',name:'合成数据源',key:'crm',lifecycle:'enabled'},
  freshness:{last_loaded_at:null,last_snapshot_id:null,stale:true},schema_drift:{reason:'schema_changed'},
};

beforeEach(()=>{
  mock.request.mockReset();
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{
  cleanup();
  vi.unstubAllGlobals();
});

function datasetRow(name:string):ReturnType<typeof within>{
  const row=screen.getByText(name).closest('tr');
  if(row===null)throw new Error('Expected a catalog row');
  return within(row);
}

it('shows returned catalog descriptions freshness and drift on the same paged GET',async()=>{
  const response:components['schemas']['DatasetList']={items:[direct,stored,noLoaded],total:23};
  const tree:components['schemas']['TreeOut']={spaces:[
    {key:'raw',label:'raw',kind:'lake',datasets:[stored,noLoaded].map(d=>({id:d.id,name:d.name,label:d.label,kind:d.kind,queryable:false,api_only:d.api_only}))},
    {key:'crm',label:'合成数据源',kind:'source',datasets:[{id:direct.id,name:direct.name,label:direct.label,kind:direct.kind,queryable:false,api_only:direct.api_only}]},
  ]};
  mock.request.mockImplementation(async(_method:string,path:string)=>path==='/catalog/tree?purpose=query'?tree:response);
  render(<MemoryRouter initialEntries={['/catalog?q=orders&limit=20&offset=20']}><Catalog/></MemoryRouter>);
  await screen.findByText('raw.orders');
  expect(mock.request).toHaveBeenCalledTimes(2);
  expect(mock.request.mock.calls.filter(([,path])=>path.startsWith('/datasets?'))).toHaveLength(1);
  expect(mock.request).toHaveBeenCalledWith('GET','/catalog/tree?purpose=query',expect.objectContaining({signal:expect.anything()}));
  expect(mock.request).toHaveBeenCalledWith('GET','/datasets?limit=20&offset=20&q=orders',expect.objectContaining({signal:expect.anything()}));

  const file=datasetRow('raw.orders');
  expect(file.getByText(preview+'…')).toBeTruthy();
  expect(file.queryByText(preview+'后续说明')).toBeNull();
  expect(file.getByText('最近写入：2026-12-25 00:01').getAttribute('title')).toBe('2026-12-25 00:01:02（业务时区 Asia/Shanghai）');

  const pending=datasetRow('raw.orders_new');
  expect(pending.getByText('最近写入：未提供时间')).toBeTruthy();
  expect(pending.getByText('留存档案说明')).toBeTruthy();

  const archived=datasetRow('crm.orders_archived');
  expect(archived.getByText('已登记的直连订单表')).toBeTruthy();
  expect(archived.getByText('数据状态过旧')).toBeTruthy();
  expect(archived.getByText('结构已变化')).toBeTruthy();
  expect(archived.getByRole('link').getAttribute('href')).toBe('/datasets/'+direct.id);
});
