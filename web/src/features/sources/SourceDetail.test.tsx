import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SourceDetail } from './SourceDetail';
import type { Source } from './types';

const mocks=vi.hoisted(()=>({read:vi.fn(),mutate:vi.fn()}));
vi.mock('../../shared/useRequest',()=>({useRequest:mocks.read}));
vi.mock('../../app/session',()=>({useSession:()=>({me:{features:['df.source.manage'],deployment:{worker:true},timezone:'UTC'}}),useUnsaved:vi.fn()}));
vi.mock('../../api/client',()=>({request:mocks.mutate,uploadForm:mocks.mutate,ApiError:class extends Error{}}));

const source:Source={
 id:'sample-id',key:'sample',name:'演示文件',type:'file',description:'测试',config:{},config_redacted:false,
 credentials:{},allow_actions:false,max_concurrency:2,query_timeout_seconds:30,lifecycle:'draft',
 connectivity:{status:'ok',category:'',checked_at:null,config_version_tested:1,needs_retest:false},
 discovery:{status:'stale',discovered_at:null,last_seq:null,truncated:false},
 config_version:1,owner:{id:'u',name:'合成成员'},created_at:'2026-12-24T00:00:00Z',updated_at:'2026-12-24T00:00:00Z',
 network:{},my_actions:['discover'],
};
beforeEach(()=>{
  vi.stubGlobal('matchMedia',vi.fn((media:string)=>({matches:false,media,onchange:null,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>vi.unstubAllGlobals());
function show(value:Source){
  mocks.read.mockReturnValue({data:value,error:null,busy:false,retry:vi.fn()});
  return render(<MemoryRouter initialEntries={['/sources/sample-id']}><Routes><Route path="/sources/:id" element={<SourceDetail/>}/></Routes></MemoryRouter>);
}
describe('source effective permission and status',()=>{
  it('shows distinct lifecycle, connectivity and discovery, but no write controls to discover-only user',()=>{
    show(source);
    expect(screen.getByText('启用：草稿')).toBeTruthy();
    expect(screen.getByText('连通：通过')).toBeTruthy();
    expect(screen.getByText('发现：结构过旧')).toBeTruthy();
    expect(screen.queryByRole('button',{name:'测试已存配置'})).toBeNull();
    expect(screen.queryByLabelText('选择文件')).toBeNull();
  });
  it('only exposes real write controls after effective server manage is present',()=>{
    show({...source,my_actions:['discover','manage']});
    expect(screen.getByRole('button',{name:'测试已存配置'})).toBeTruthy();
    expect(screen.getByLabelText('选择文件')).toBeTruthy();
  });
});
