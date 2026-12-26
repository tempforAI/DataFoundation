import { Alert, Button, Card, Descriptions, InputNumber, Modal, Progress, Select, Space, Switch, Table, Tag, Typography } from 'antd';
import { useCallback, useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useUnsaved } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';

type Settings = components['schemas']['AiSettingsView'];
type Patch = components['schemas']['AiSettingsPatch'];
type Usage = components['schemas']['AiUsageView'];
const FLAGS = ['connect','catalog','metric_draft','ask','dashboard','insight','model_draft','quality_rule'] as const;
type Flag = typeof FLAGS[number];
const LABELS: Record<Flag, string> = {connect:'智能接入',catalog:'智能编目',metric_draft:'指标拟定',ask:'智能问数',dashboard:'智能面板',insight:'解读与洞察',model_draft:'智能建模',quality_rule:'质量规则'};
const ACTIVE = new Set<Flag>(['connect','catalog']);
type Editable = {features: Record<Flag, boolean>; monthly: number|null; daily: number|null; samples:boolean};
function fromSettings(value:Settings):Editable {
  return {features:Object.fromEntries(FLAGS.map(key=>[key,value.features[key]===true])) as Record<Flag,boolean>,monthly:value.monthly_token_limit,daily:value.user_daily_token_limit,samples:value.samples_to_model};
}
export function settingsInput(value:Editable,baseline:Settings):Patch {
  const valid=(n:number|null):n is number=>n!==null&&Number.isSafeInteger(n)&&n>=0;
  if(!valid(value.monthly)||!valid(value.daily))throw new Error('额度必须是非负安全整数，0 表示不限。');
  const previous=fromSettings(baseline);
  const features=Object.fromEntries(FLAGS.filter(key=>value.features[key]!==previous.features[key]).map(key=>[key,value.features[key]]));
  const changes:Patch={};
  if(Object.keys(features).length)changes.features=features;
  if(value.monthly!==previous.monthly)changes.monthly_token_limit=value.monthly;
  if(value.daily!==previous.daily)changes.user_daily_token_limit=value.daily;
  if(value.samples!==previous.samples)changes.samples_to_model=value.samples;
  return changes;
}
function integer(value:number):string{return Number.isSafeInteger(value)&&value>=0?value.toLocaleString('zh-CN'):'—';}
function Form({info,onSaved}:{info:Settings;onSaved:()=>void}):ReactElement {
  const [current,setCurrent]=useState(info);const [draft,setDraft]=useState(()=>fromSettings(info));
  const [busy,setBusy]=useState(false);const [saved,setSaved]=useState(false);const [error,setError]=useState<unknown>(null);const [validation,setValidation]=useState('');const [sampleConfirm,setSampleConfirm]=useState(false);
  const dirty=JSON.stringify(draft)!==JSON.stringify(fromSettings(current));
  const unsaved=useCallback(()=>dirty?({editor:'form' as const}):null,[dirty]);useUnsaved(unsaved);
  function edit(change:Partial<Editable>):void {setDraft(old=>({...old,...change}));setSaved(false);setValidation('');}
  async function save():Promise<void>{
    if(busy||!dirty)return;setValidation('');setError(null);setSaved(false);
    let body:Patch;try{body=settingsInput(draft,current);}catch(err){setValidation(err instanceof Error?err.message:'额度无效。');return;}
    setBusy(true);try{const result=await request<Settings>('PUT','/ai/settings',{body});setCurrent(result);setDraft(fromSettings(result));setSaved(true);onSaved();}catch(err){setError(err);}finally{setBusy(false);}
  }
  return <Card title="智能能力与额度">
    <Space direction="vertical" size="middle" style={{width:'100%'}}>
      <Descriptions size="small" column={2} items={[{key:'p',label:'部署提供方',children:current.provider},{key:'m',label:'模型',children:current.model??'未配置'},{key:'enabled',label:'部署总开关',children:current.enabled?<Tag color="green">已开启</Tag>:<Tag>未开启</Tag>}]} />
      {current.provider==='fake'&&<Alert type="info" showIcon message="当前为规则测试桩，不是真实模型。"/>}
      {!current.enabled&&<Alert type="warning" showIcon message="部署智能能力未开启；保存设置不会启动模型调用。"/>}
      <Table pagination={false} size="small" rowKey="key" dataSource={FLAGS.map(key=>({key,label:LABELS[key]}))} columns={[{title:'能力',dataIndex:'label'},{title:'当前阶段',render:(_v,row)=>ACTIVE.has(row.key)?'已接入':'尚未开通，仅保存设置'},{title:'允许模型辅助',render:(_v,row)=><Switch aria-label={row.label} checked={draft.features[row.key]} disabled={busy} onChange={value=>edit({features:{...draft.features,[row.key]:value}})} />}]} />
      <Space wrap align="start">
        <label>每月 token 上限（0 不限）<br/><InputNumber aria-label="每月 token 上限" min={0} max={Number.MAX_SAFE_INTEGER} precision={0} value={draft.monthly} disabled={busy} onChange={monthly=>edit({monthly})} /></label>
        <label>每人每天 token 上限（0 不限）<br/><InputNumber aria-label="每人每天 token 上限" min={0} max={Number.MAX_SAFE_INTEGER} precision={0} value={draft.daily} disabled={busy} onChange={daily=>edit({daily})}/></label>
      </Space>
      <Space><Switch aria-label="允许样例值进提示词" checked={draft.samples} disabled={busy} onChange={on=>on?setSampleConfirm(true):edit({samples:false})}/><Typography.Text>允许样例值进入提示词</Typography.Text></Space>
      <Alert type="warning" showIcon message="这项设置是数据发送许可；启用真实模型时，未来支持的功能可能将部分样例值发送给模型服务。目前阶段不发送原始样例值，不会因保存设置自动调用模型。" />
      {validation&&<Alert type="error" message={validation}/>} {error!==null&&<RequestError error={error}/>} {saved&&<Alert type="success" message="设置已保存。"/>}
      <Button type="primary" loading={busy} disabled={!dirty} onClick={()=>void save()}>保存 AI 设置</Button>
    </Space>
    <Modal title="确认允许样例值发送" open={sampleConfirm} okText="确认允许" cancelText="取消" onOk={()=>{edit({samples:true});setSampleConfirm(false);}} onCancel={()=>setSampleConfirm(false)}>
      <Typography.Paragraph>未来支持样例值的能力在真实模型开启时，可能将部分业务数据值发送到所配置的模型服务。敏感字段仍按策略裁剪；请确认你有权允许这类发送。</Typography.Paragraph>
    </Modal>
  </Card>;
}
function UsagePanel({data}:{data:Usage}):ReactElement {
  const month=data.month;
  const scale=Math.max(1,...data.by_day.map(day=>day.used));
  const ratio=month.limit>0?Math.min(100,(month.used/month.limit+month.reserved/month.limit)*100):0;
  return <Space direction="vertical" size="middle" style={{width:'100%'}}>
    <Descriptions size="small" items={[{key:'limit',label:'本月额度',children:month.limit===0?'不限':integer(month.limit)},{key:'used',label:'实际已用 token',children:integer(month.used)},{key:'reserved',label:'预约占用 token',children:integer(month.reserved)},{key:'zone',label:'业务时区',children:data.timezone}]} />
    {month.limit>0&&<Progress percent={Number(ratio.toFixed(1))} status={ratio>=100?'exception':'normal'}/>}
    <Typography.Text type="secondary">已用来自真实模型用量记录；预约占用可能包含结果未知的调用，不表示已消费。按业务时区汇总。</Typography.Text>
    <Typography.Title level={5}>按天</Typography.Title>
    <Table size="small" rowKey="day" dataSource={data.by_day} pagination={{pageSize:30,showSizeChanger:false}} locale={{emptyText:'所选期间无实际记录'}} columns={[{title:'业务日期',dataIndex:'day'},{title:'实际 token',render:(_value,row)=><Space><Progress percent={row.used/scale*100} showInfo={false} style={{width:80}}/>{integer(row.used)}</Space>},{title:'调用次数',dataIndex:'calls',render:integer}]} />
    <Typography.Title level={5}>按能力</Typography.Title>
    <Table size="small" rowKey="feature" dataSource={data.by_feature} pagination={false} locale={{emptyText:'无用量记录'}} columns={[{title:'功能',dataIndex:'feature'},{title:'输入',dataIndex:'input_tokens',render:integer},{title:'输出',dataIndex:'output_tokens',render:integer},{title:'调用',dataIndex:'calls',render:integer}]} />
    <Typography.Title level={5}>按用户</Typography.Title>
    {data.by_user_truncated&&<Alert type="info" message={`实际共有 ${integer(data.by_user_total)} 项，显示用量最高的前 1000 项。`}/>}
    <Table size="small" rowKey={row=>row.user_id??'background'} dataSource={data.by_user} pagination={{pageSize:20,showSizeChanger:false}} locale={{emptyText:'无用量记录'}} columns={[{title:'成员',render:(_value,row)=>row.user_id===null?'后台任务':row.name??row.user_id},{title:'实际 token',dataIndex:'used',render:integer},{title:'调用',dataIndex:'calls',render:integer}]} />
  </Space>;
}
export function AiSettings():ReactElement {
  const [days,setDays]=useState(30);const info=useRequest<Settings>('/ai/settings');const usage=useRequest<Usage>(`/ai/usage?days=${days}`);
  return <Space direction="vertical" size="middle" style={{width:'100%'}}>
    <Typography.Title level={3}>AI 设置与用量</Typography.Title>
    {info.error!==null?<RequestError error={info.error} retry={info.retry}/>:<Loading busy={info.busy}>{info.data&&<Form info={info.data} onSaved={usage.retry}/>}</Loading>}
    <Card title="实际用量" extra={<Select aria-label="统计天数" value={days} onChange={setDays} options={[7,30,90,365].map(value=>({value,label:`近 ${value} 天`}))}/> }>
      {usage.error!==null?<RequestError error={usage.error} retry={usage.retry}/>:<Loading busy={usage.busy}>{usage.data&&<UsagePanel data={usage.data}/>}</Loading>}
    </Card>
  </Space>;
}
