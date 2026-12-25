import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import { DatasetRetire } from './DatasetRetire';
import { Dataset } from './Dataset';
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.dataset.manage']}})}));

const mock = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'), request: mock.request,
}));
const ds: components['schemas']['DatasetDetail'] = {
  id:'dataset', kind:'federated', origin:'table', api_only:false, columns:[],
  description:'', name:'orders', label:'Orders', full_name:'sales.orders',
  freshness:{last_loaded_at:null,last_snapshot_id:null,stale:true}, large_table:false,
  my_actions:['discover','retire'], owner:{id:'u',name:'Owner'}, policy_version:7,
  primary_key:['id'], quality_status:'unknown', required_filters:[], row_estimate:null,
  row_meaning:'', schema_drift:{reason:'schema_changed'}, source:null, source_config_version:3,
  space:'sales', storage:null, created_at:'2026-12-24T00:00:00Z',
  updated_at:'2026-12-24T01:00:00Z', upstream_deleted:false,
};
beforeEach(() => {
  mock.request.mockReset();
  vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),
    addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(() => {cleanup();vi.unstubAllGlobals();});
function openAndType(name = ds.full_name): HTMLButtonElement {
  fireEvent.click(screen.getByRole('button',{name:'移除数据集登记'}));
  fireEvent.change(screen.getByRole('textbox',{name:'完整数据集名称'}),{target:{value:name}});
  return screen.getByRole('button',{name:/确认移除登记/}) as HTMLButtonElement;
}
it('requires the exact full name, captures CAS and navigates only on true 204 completion',async()=>{
  let complete: () => void = () => { throw new Error('request not started'); };
  mock.request.mockImplementation(() => new Promise<void>(resolve => {complete = resolve;}));
  const onRetired=vi.fn();
  render(<DatasetRetire dataset={ds} feature onRetired={onRetired} onRefresh={vi.fn()}/>);
  const confirm=openAndType('Orders');
  expect(confirm.disabled).toBe(true);
  fireEvent.change(screen.getByRole('textbox',{name:'完整数据集名称'}),{target:{value:ds.full_name}});
  expect(confirm.disabled).toBe(false);
  fireEvent.click(confirm);fireEvent.click(confirm);
  expect(mock.request).toHaveBeenCalledTimes(1);
  expect(mock.request).toHaveBeenCalledWith('DELETE','/datasets/dataset',{body:{confirm:true,if_updated_at:ds.updated_at,policy_version:7}});
  expect(onRetired).not.toHaveBeenCalled();
  complete();
  await waitFor(()=>expect(onRetired).toHaveBeenCalledTimes(1));
});
it('requires the actual retire capability and feature; never guesses from manage',()=>{
  const props={onRetired:vi.fn(),onRefresh:vi.fn()};
  const {rerender}=render(<DatasetRetire dataset={{...ds,my_actions:['manage','discover']}} feature {...props}/>);
  expect(screen.queryByRole('button',{name:'移除数据集登记'})).toBeNull();
  rerender(<DatasetRetire dataset={ds} feature={false} {...props}/>);
  expect(screen.queryByRole('button',{name:'移除数据集登记'})).toBeNull();
  rerender(<DatasetRetire dataset={{...ds,kind:'lake',storage:'file_snapshot'}} feature {...props}/>);
  expect(screen.queryByRole('button',{name:'移除数据集登记'})).toBeNull();
  rerender(<DatasetRetire dataset={{...ds,policy_version:null}} feature {...props}/>);
  expect(screen.queryByRole('button',{name:'移除数据集登记'})).toBeNull();
});
it('does not retry or expose anonymous blocker identifiers on 409',async()=>{
  mock.request.mockRejectedValue(new ApiError({status:409,code:'dataset_in_use',message:'blocked',
    details:[{kind:'action',id:'visible-id',name:'发货动作',effect:'blocked'},
      {kind:'dependency',id:'unexpected-hidden-id',name:'unexpected-hidden-name',effect:'blocked'}]}));
  const onRetired=vi.fn(),onRefresh=vi.fn();
  render(<DatasetRetire dataset={ds} feature onRetired={onRetired} onRefresh={onRefresh}/>);
  fireEvent.click(openAndType());
  expect(await screen.findByText('存在下游依赖，未移除登记')).toBeTruthy();
  expect(screen.getByText('发货动作')).toBeTruthy();
  expect(screen.queryByText('unexpected-hidden-name')).toBeNull();
  expect(screen.queryByText('unexpected-hidden-id')).toBeNull();
  expect(onRetired).not.toHaveBeenCalled();
  expect((screen.getByRole('button',{name:/确认移除登记/}) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button',{name:'返回并刷新登记'}));
  expect(onRefresh).toHaveBeenCalledTimes(1);expect(mock.request).toHaveBeenCalledTimes(1);
});
it('does not replace a captured CAS after the detail changes',()=>{
  const props={onRetired:vi.fn(),onRefresh:vi.fn()};
  const {rerender}=render(<DatasetRetire dataset={ds} feature {...props}/>);
  openAndType();
  rerender(<DatasetRetire dataset={{...ds,policy_version:8}} feature {...props}/>);
  expect(screen.getByText('登记或权限已变化，请重新核对后打开确认窗口。')).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:'确认移除登记'}));
  expect(mock.request).not.toHaveBeenCalled();
});
it('requests no write for a canceled confirmation',()=>{
  render(<DatasetRetire dataset={ds} feature onRetired={vi.fn()} onRefresh={vi.fn()}/>);
  openAndType();
  fireEvent.click(screen.getByRole('button',{name:/^返\s*回$/}));
  expect(mock.request).not.toHaveBeenCalled();
});

it('the real Dataset detail page leaves for the catalog only after confirmed deletion', async () => {
  mock.request.mockImplementation(async (method: string) => method === 'GET' ? ds : undefined);
  render(<MemoryRouter initialEntries={['/datasets/dataset']}><Routes>
    <Route path="/datasets/:id" element={<Dataset/>}/>
    <Route path="/catalog" element={<div>目录已返回</div>}/>
  </Routes></MemoryRouter>);
  await screen.findByRole('button',{name:'移除数据集登记'});
  fireEvent.click(openAndType());
  expect(await screen.findByText('目录已返回')).toBeTruthy();
  expect(mock.request).toHaveBeenCalledWith('DELETE','/datasets/dataset',{body:{
    confirm:true,if_updated_at:ds.updated_at,policy_version:7,
  }});
});
