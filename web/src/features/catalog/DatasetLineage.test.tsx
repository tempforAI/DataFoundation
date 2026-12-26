import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { ApiError } from '../../api/client';
import { DatasetLineage } from './DatasetLineage';

const mock=vi.hoisted(()=>({request:vi.fn()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
const ds='00000000-0000-0000-0000-000000000001';
const source='00000000-0000-0000-0000-000000000002';
const graph:components['schemas']['GraphOut']={nodes:[{type:'dataset',id:ds,name:'raw.orders',label:'订单'},{type:'source',id:source,name:'inventory',label:'库存来源'}],edges:[{from:'source:'+source,to:'dataset:'+ds,via:{type:'registration',id:ds}}],hidden_count:2,truncated:false};
beforeEach(()=>mock.request.mockReset());
afterEach(cleanup);
function view(sourceLink=false){render(<MemoryRouter><DatasetLineage dataset={ds} sourceLink={sourceLink}/></MemoryRouter>);}
function open(){fireEvent.click(screen.getByRole('button',{name:'查看表级血缘'}));}
it('loads the real encoded route only when opened, shows only returned visible nodes and hidden count',async()=>{
  mock.request.mockResolvedValue(graph);
  view();expect(mock.request).not.toHaveBeenCalled();open();
  expect(await screen.findByText('库存来源')).toBeTruthy();
  expect(mock.request).toHaveBeenCalledWith('GET','/lineage/graph?node=dataset%3A'+ds+'&direction=up&depth=2',expect.objectContaining({signal:expect.anything()}));
  expect(screen.queryByRole('link',{name:'库存来源'})).toBeNull();
  expect(screen.getByText('另有 2 个节点当前不可见。')).toBeTruthy();
  fireEvent.click(screen.getByRole('radio',{name:'下游'}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('GET','/lineage/graph?node=dataset%3A'+ds+'&direction=down&depth=2',expect.anything()));
});
it('displays only genuine visible edges and source link when enabled',async()=>{
  mock.request.mockResolvedValue({...graph,truncated:true,edges:[...graph.edges,{from:'source:hidden-id',to:'dataset:'+ds,via:{type:'registration',id:ds}}]});
  view(true);open();
  const link=await screen.findByRole('link',{name:'库存来源'});
  expect(link.getAttribute('href')).toBe('/sources/'+source);
  expect(screen.getByText('血缘图达到显示上限，仅展示部分已登记边。')).toBeTruthy();
  expect(screen.queryByText('source:hidden-id')).toBeNull();
});
it('refetches on reopening, and revoked source does not leave a cached graph',async()=>{
  mock.request.mockResolvedValueOnce(graph).mockRejectedValueOnce(new ApiError({status:404,code:'resource_not_found',message:'not found'}));
  view();open();expect(await screen.findByText('库存来源')).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:'收起血缘'}));
  expect(screen.queryByText('库存来源')).toBeNull();
  open();expect(await screen.findByText('找不到该对象，或你没有权限查看')).toBeTruthy();
  expect(screen.queryByText('库存来源')).toBeNull();
});
