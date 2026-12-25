import { cleanup,fireEvent,render,screen,waitFor } from '@testing-library/react';
import { afterEach,beforeEach,expect,it,vi } from 'vitest';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { ApiDraftImport } from './ApiDraftImport';

const mock=vi.hoisted(()=>({request:vi.fn()}));
vi.mock('../../api/client',async()=>({...await vi.importActual<typeof ClientModule>('../../api/client'),request:mock.request}));
const reply:components['schemas']['DraftOut']={
  id:'draft',kind:'api_spec',status:'pending',content:{base_url:'https://synthetic.invalid/v1',auth:{type:'bearer',secret:'token'}},
  checks:{review_required:true},created_at:'2026-12-24T00:00:00Z',expires_at:'2026-12-31T00:00:00Z',ai:{provider:'fake',model:'fake'},
};
beforeEach(()=>{
  mock.request.mockReset();mock.request.mockResolvedValue(reply);
  vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addListener:vi.fn(),removeListener:vi.fn(),addEventListener:vi.fn(),removeEventListener:vi.fn(),dispatchEvent:vi.fn()})));
});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
it('uses explicitly confirmed base and does not save or apply before separate click',async()=>{
  const onApply=vi.fn();render(<ApiDraftImport onApply={onApply} disabled={false}/>);
  fireEvent.click(screen.getByRole('button',{name:'从接口文档识别规格'}));
  fireEvent.change(screen.getByLabelText('实际接口基地址'),{target:{value:'https://synthetic.invalid/v1'}});
  fireEvent.change(screen.getByLabelText('接口文档'),{target:{value:'GET /items'}});
  expect(mock.request).not.toHaveBeenCalled();expect(onApply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'生成草稿'}));
  await waitFor(()=>expect(mock.request).toHaveBeenCalledWith('POST','/ai/connect/api-spec',{body:{document:'GET /items',base_url:'https://synthetic.invalid/v1',doc_format:'auto',auth_type:'auto'}}));
  expect(await screen.findByText(/草稿编号：draft/)).toBeTruthy();expect(onApply).not.toHaveBeenCalled();
  const apply=screen.getByRole('button',{name:'采用草稿'});
  await waitFor(()=>expect((apply as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(apply);
  expect(onApply).toHaveBeenCalledWith(reply.content,'token');
  expect(mock.request).toHaveBeenCalledTimes(1);
});
it('rejects embedded URL credential rather than sending it to the draft API',()=>{
  render(<ApiDraftImport onApply={vi.fn()} disabled={false}/>);
  fireEvent.click(screen.getByRole('button',{name:'从接口文档识别规格'}));
  fireEvent.change(screen.getByLabelText('实际接口基地址'),{target:{value:'https://user:fixture@synthetic.invalid'}});
  fireEvent.change(screen.getByLabelText('接口文档'),{target:{value:'GET /items'}});
  fireEvent.click(screen.getByRole('button',{name:'生成草稿'}));
  expect(screen.getByText('请明确填写不带凭证、查询参数或片段的 HTTP(S) 基地址。')).toBeTruthy();
  expect(mock.request).not.toHaveBeenCalled();
});
