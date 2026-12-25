import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { components } from '../../api/schema';
import type * as ClientModule from '../../api/client';
import { AiSettings, settingsInput } from './AiSettings';

const fake=vi.hoisted(()=>({request:vi.fn()}));
vi.mock('../../api/client',async()=>{const actual=await vi.importActual<typeof ClientModule>('../../api/client');return {...actual,request:fake.request};});
vi.mock('../../app/session',()=>({useUnsaved:()=>undefined}));
const info:components['schemas']['AiSettingsView']={provider:'fake',model:'fake-rules-v1',enabled:true,features:{connect:true,catalog:true,metric_draft:true,ask:true,dashboard:true,insight:true,model_draft:true,quality_rule:true},monthly_token_limit:50,user_daily_token_limit:20,samples_to_model:false};
const used:components['schemas']['AiUsageView']={month:{used:20,limit:50,reserved:5},by_feature:[{feature:'ai.connect_api',input_tokens:12,output_tokens:8,used:20,calls:1}],by_user:[{user_id:null,name:null,input_tokens:12,output_tokens:8,used:20,calls:1}],by_day:[{day:'2026-12-25',input_tokens:12,output_tokens:8,used:20,calls:1}],by_user_total:1,by_user_truncated:false,timezone:'Asia/Shanghai'};
beforeEach(()=>{fake.request.mockReset();});
it('serializes the edited fields only and rejects unsafe numeric input',()=>{
 const draft={features:{connect:true,catalog:false,metric_draft:true,ask:true,dashboard:true,insight:true,model_draft:true,quality_rule:true},monthly:50,daily:20,samples:false};
 expect(settingsInput(draft,info)).toEqual({features:{catalog:false}});
 expect(()=>settingsInput({...draft,monthly:Number.MAX_SAFE_INTEGER+1},info)).toThrow();
});
it('renders real usage, requires explicit confirmation before saving sample permission',async()=>{
 fake.request.mockImplementation(async(method,path,opts)=>{
   if(path==='/ai/settings'&&method==='PUT')return {...info,samples_to_model:opts.body.samples_to_model};
   if(path==='/ai/settings')return info;
   if(path==='/ai/usage?days=30')return used;
   throw new Error(`unexpected request ${String(method)} ${String(path)}`);
 });
 render(<AiSettings/>);
 expect(await screen.findByText('当前为规则测试桩，不是真实模型。')).toBeTruthy();
 expect(await screen.findByText('后台任务')).toBeTruthy();
 expect(screen.getByText('Asia/Shanghai')).toBeTruthy();
 fireEvent.click(screen.getByRole('switch',{name:'允许样例值进提示词'}));
 expect(await screen.findByRole('button',{name:'确认允许'})).toBeTruthy();
 expect(fake.request.mock.calls.some(call=>call[0]==='PUT')).toBe(false);
 fireEvent.click(screen.getByRole('button',{name:'确认允许'}));
 fireEvent.click(screen.getByRole('button',{name:'保存 AI 设置'}));
 await waitFor(()=>expect(fake.request).toHaveBeenCalledWith('PUT','/ai/settings',{body:{samples_to_model:true}}));
 expect(await screen.findByText('设置已保存。')).toBeTruthy();
});
