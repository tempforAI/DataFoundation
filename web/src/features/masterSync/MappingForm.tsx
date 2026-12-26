import { Alert, Button, Checkbox, Input, InputNumber, Space, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession, useUnsaved } from '../../app/session';
import { RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { allowedColumns, fileCandidate, initialDraft, inputOf } from './model';
import type { Capabilities, Detail, Draft, Mapping } from './model';

type Part = components['schemas']['IdentityPartBody'];
function Parts({ title, rows, columns, limit, disabled, onChange }: {
  title:string; rows:Part[]; columns:string[]; limit:number; disabled:boolean; onChange:(v:Part[])=>void;
}): ReactElement {
  function change(i:number, key:'property'|'column', value:string):void {
    onChange(rows.map((p,j)=>i===j?{...p,[key]:value}:p));
  }
  return <Space direction="vertical" style={{width:'100%'}}>
    <Typography.Text strong>{title}</Typography.Text>
    {rows.map((row,i)=><Space key={i} wrap>
      <Input aria-label={title+'属性 '+(i+1)} value={row.property} disabled={disabled} placeholder="主程序属性 key" maxLength={64} onChange={e=>change(i,'property',e.target.value)}/>
      <select aria-label={title+'源字段 '+(i+1)} value={row.column} disabled={disabled} onChange={e=>change(i,'column',e.target.value)}>
        <option value="">选择实际源字段</option>{columns.map(c=><option key={c} value={c}>{c}</option>)}
      </select>
      <Button aria-label={title+'移除 '+(i+1)} disabled={disabled} onClick={()=>onChange(rows.filter((_,j)=>i!==j))}>移除</Button>
    </Space>)}
    <Button disabled={disabled||rows.length>=limit} onClick={()=>onChange([...rows,{property:'',column:''}])}>添加{title}</Button>
  </Space>;
}

export function MappingForm({ mapping, onClose, onSaved }: {
  mapping?:Mapping; onClose:()=>void; onSaved:(value:Mapping)=>void;
}):ReactElement {
  const {me}=useSession();
  const [draft,setDraft]=useState(()=>initialDraft(mapping));
  const [q,setQ]=useState('');
  const [dirty,setDirty]=useState(false);
  const [busy,setBusy]=useState(false);
  const lock=useRef(false);const mounted=useRef(false);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  const [error,setError]=useState<unknown>(null);
  const catalog=me.features.includes('df.catalog.view');
  useUnsaved(()=>dirty?{editor:'form'}:null);
  const list=useRequest<components['schemas']['DatasetList']>(catalog?'/datasets?kind=lake&limit=100&offset=0'+(q?'&q='+encodeURIComponent(q):''):null);
  const details=useRequest<Detail>(catalog&&draft.source?'/datasets/'+encodeURIComponent(draft.source):null);
  const eligible=list.data?.items.filter(fileCandidate)??[];
  const source=details.data;
  const columns=source&&source.id===draft.source&&fileCandidate(source)?allowedColumns(source):[];
  const body=inputOf(draft,source,mapping);
  const feature=me.features.includes('df.master_sync.manage');
  const caps=useRequest<Capabilities>(feature?'/master-syncs/capabilities':null);
  const manual=feature&&caps.data?.manual===true;
  const cron=manual&&caps.data?.cron===true;
  const cronNeeded=draft.schedule.type==='cron'||mapping?.schedule.type==='cron';
  const activeCron=mapping?.schedule.type==='cron'&&mapping.enabled;
  const permitted=manual&&(!cronNeeded||cron);
  function set<K extends keyof Draft>(key:K,value:Draft[K]):void{
    setDraft(d=>({...d,[key]:value}));setDirty(true);setError(null);
  }
  async function save():Promise<void>{
    if(!body||!permitted||lock.current)return;
    lock.current=true;setBusy(true);setError(null);
    try{
      const current=await request<Capabilities>('GET','/master-syncs/capabilities');
      if(current.manual!==true||cronNeeded&&current.cron!==true) {
        caps.retry();
        throw new ApiError({status:409,code:'worker_required',message:'同步执行器能力已变化'});
      }
      if(mapping){
        const latest=await request<Mapping>('GET','/master-syncs/'+encodeURIComponent(mapping.id));
        if(latest.updated_at!==mapping.updated_at)throw new Error('映射已变化，请关闭并刷新详情。');
      }
      const value=await request<Mapping>(mapping?'PUT':'POST',mapping?'/master-syncs/'+encodeURIComponent(mapping.id):'/master-syncs',{body});
      if(mounted.current){setDirty(false);onSaved(value);}
    }catch(err){if(mounted.current)setError(err);}finally{lock.current=false;if(mounted.current)setBusy(false);}
  }
  return <Space direction="vertical" style={{width:'100%'}}>
    <Alert type="info" showIcon message={cron?"支持手动或周期同步已登记的小型文件快照；不启用删除标记或自定义过滤。":"仅手动同步已登记的小型文件快照；不启用周期调度、删除标记或自定义过滤。"}
      description="主程序对象及属性 key 需明确填写，服务端会核验真实对象、负责人完整读取权限和专用执行器。"/>
    {caps.error!==null&&<RequestError error={caps.error} retry={caps.retry}/>}
    {cronNeeded&&!cron&&<Alert type="warning" message="周期执行器当前不可用，不能保存周期配置。"/>}
    {!catalog&&<Alert type="warning" message="缺少数据目录权限，无法选择当前可读取的源。"/>}
    <label>映射 key<Input aria-label="映射 key" value={draft.key} disabled={Boolean(mapping)||busy} onChange={e=>set('key',e.target.value)} maxLength={64}/></label>
    <label>名称<Input aria-label="映射名称" value={draft.name} disabled={busy} onChange={e=>set('name',e.target.value)} maxLength={50}/></label>
    <Input.Search aria-label="搜索文件快照" placeholder="按名称搜索可见文件快照" onSearch={setQ}/>
    {list.error!==null&&<RequestError error={list.error} retry={list.retry}/>}
    <label>源文件快照<select aria-label="源文件快照" value={draft.source} disabled={busy||!catalog}
      onChange={e=>{setDraft(d=>({...d,source:e.target.value,identity:[{property:'',column:''}],fields:[{property:'',column:''}]}));setDirty(true);setError(null);}}>
      <option value="">选择源文件快照</option>
      {source&&source.id===draft.source&&!eligible.some(x=>x.id===source.id)&&fileCandidate(source)&&<option value={source.id}>{source.full_name}</option>}
      {eligible.map(ds=><option key={ds.id} value={ds.id}>{ds.full_name}</option>)}
    </select></label>
    {details.error!==null&&<RequestError error={details.error} retry={details.retry}/>}
    {draft.source&&source&&!fileCandidate(source)&&<Alert type="warning" message="当前数据集不满足已验证的小型文件快照范围。"/>}
    <label>目标对象 key<Input aria-label="目标对象 key" value={draft.object} disabled={busy} maxLength={64} onChange={e=>set('object',e.target.value)}/></label>
    <label>识别方式<select aria-label="识别方式" value={draft.mode} disabled={busy}
      onChange={e=>set('mode',e.target.value==='unique_property'?'unique_property':'identity')}>
      <option value="identity">对象识别键</option><option value="unique_property">唯一属性</option>
    </select></label>
    <Parts title="识别映射" rows={draft.identity} columns={columns} limit={draft.mode==='unique_property'?1:3} disabled={busy} onChange={v=>set('identity',v)}/>
    <Parts title="字段映射" rows={draft.fields} columns={columns} limit={100} disabled={busy} onChange={v=>set('fields',v)}/>
    <label>每批上限<InputNumber aria-label="每批上限" min={1} max={500} value={draft.batch} disabled={busy} onChange={v=>set('batch',v??0)}/></label>
    {(cron||cronNeeded)&&<label>运行方式<select aria-label="运行方式" value={draft.schedule.type}
      disabled={busy||!cron} onChange={e=>{if(activeCron&&e.target.value!=='cron')return;set('schedule',e.target.value==='cron'
        ?{type:'cron',cron:'',timezone:me.timezone}:{type:'manual'});}}>
      <option value="manual" disabled={activeCron}>手动</option><option value="cron">周期（cron）</option>
    </select></label>}
    {draft.schedule.type==='cron'&&<>
      <label>cron 表达式<Input aria-label="cron 表达式" value={draft.schedule.cron??''} disabled={busy||!cron}
        placeholder="例如 0 2 * * *" onChange={e=>set('schedule',{...draft.schedule,cron:e.target.value})}/></label>
      <label>调度时区<Input aria-label="调度时区" value={draft.schedule.timezone??''} disabled={busy||!cron}
        placeholder={me.timezone} onChange={e=>set('schedule',{...draft.schedule,timezone:e.target.value})}/></label>
      <Typography.Text type="secondary">服务端校验表达式、IANA 时区与当前最小间隔{typeof caps.data?.min_interval_seconds==='number'?('（'+caps.data.min_interval_seconds+' 秒）'):''}；保存只登记计划，不代表实际运行完成。</Typography.Text>
    </>}
    {activeCron&&<Typography.Text type="secondary">如需停用或切换为手动，请先在详情页明确确认停用周期调度。</Typography.Text>}
    <Checkbox checked={draft.enabled} disabled={busy||!permitted||activeCron} onChange={e=>{if(!activeCron)set('enabled',e.target.checked);}}>{draft.schedule.type==='cron'?'启用周期调度（保存仅登记计划）':'启用手动运行（保存不执行同步）'}</Checkbox>
    {error instanceof ApiError&&error.code==='worker_required'&&<Alert type="warning" message="主数据同步专用执行器当前不可用，未保存映射。"/>}
    {error instanceof ApiError&&error.code==='schedule_interval_too_short'&&<Alert type="warning" message="计划间隔低于服务端当前最小限制，未保存映射。"/>}
    {error instanceof ApiError&&error.code==='schedule_cron_invalid'&&<Alert type="warning" message="周期表达式或调度时区未通过服务端校验，未保存映射。"/>}
    {error!==null&&<RequestError error={error}/>}
    <Space><Button disabled={busy} onClick={onClose}>返回</Button><Button type="primary" loading={busy} disabled={!body||!permitted||busy} onClick={()=>{void save();}}>{draft.schedule.type==='cron'?'保存周期映射':'保存手动映射'}</Button></Space>
  </Space>;
}
