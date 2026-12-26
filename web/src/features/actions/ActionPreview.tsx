import { Alert, Button, Card, Checkbox, Input, Modal, Select, Space, Table, Tag, Typography } from 'antd';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError,request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession,useUnsaved } from '../../app/session';
import { businessTime } from '../../shared/format';
import { RequestError } from '../../shared/RequestState';
import { canCancel,collectParams,mayExecute,mayManage,parameters,RUN_STATUS } from './model';
import type {Action,Preview,Run} from './model';
export function ActionPreviewPanel({action,onChanged}:{action:Action;onChanged:()=>void}):ReactElement {
 const {me}=useSession();const [values,setValues]=useState<Record<string,string>>({});const [preview,setPreview]=useState<Preview|null>(null);const [run,setRun]=useState<Run|null>(null);const [error,setError]=useState<unknown>(null);const [validation,setValidation]=useState('');const [busy,setBusy]=useState(false);const [confirm,setConfirm]=useState(false);const [ack,setAck]=useState(false);const [executionRequested,setExecutionRequested]=useState(false);const current=useRef<AbortController|null>(null);
 const blocked=executionRequested&&(run?.status==='pending_confirmation'||run?.status==='unknown'||run?.status==='running');
 const manage=mayManage(action,me.features);const writer=action.enabled&&action.my_actions?.includes('write')===true;
 const dirty=useCallback(()=>Object.keys(values).length>0?({editor:'form' as const}):null,[values]);useUnsaved(dirty);
 useEffect(()=>()=>current.current?.abort(),[]);
 useEffect(()=>{if(run?.status!=='running')return;const id=run.id;let stopped=false;let timer=0;const ctl=new AbortController();const poll=async():Promise<void>=>{try{const data=await request<Run>('GET','/action-runs/'+encodeURIComponent(id),{signal:ctl.signal});if(stopped)return;setRun(data);if(data.status==='running')timer=window.setTimeout(()=>{void poll();},1500);else onChanged();}catch(err){if(!stopped)setError(err);}};timer=window.setTimeout(()=>{void poll();},1500);return()=>{stopped=true;ctl.abort();window.clearTimeout(timer);};},[run?.id,run?.status,onChanged]);
 function invalidate(key:string,value:string|undefined):void{if(busy||blocked||run?.status==='running')return;setValues(previous=>value===undefined?Object.fromEntries(Object.entries(previous).filter(([k])=>k!==key)):{...previous,[key]:value});setPreview(null);setRun(null);setExecutionRequested(false);setConfirm(false);setAck(false);}
 async function propose(authorTrial:boolean):Promise<void>{if(busy||blocked||run?.status==='unknown'||run?.status==='running'||(authorTrial?!manage:!writer))return;setError(null);setValidation('');setPreview(null);setRun(null);setExecutionRequested(false);setConfirm(false);setAck(false);
  try{const params=collectParams(action.params_schema,values);const body:components['schemas']['PreviewBody']={params,author_trial:authorTrial};setBusy(true);
   const response=await request<Preview>('POST','/actions/'+encodeURIComponent(action.id)+'/preview',{body});const persisted=await request<Run>('GET','/action-runs/'+encodeURIComponent(response.action_run_id));
   if(persisted.id!==response.action_run_id||persisted.requested_by.id!==me.user.id||persisted.action.id!==action.id||persisted.channel!=='web')throw new Error('预演记录与当前用户或动作不匹配。');
   setPreview(response);setRun(persisted);setValues({});onChanged();
  }catch(err){setError(err);if(err instanceof Error&&!(err instanceof ApiError))setValidation(err.message);}finally{setBusy(false);}}
 async function refresh():Promise<void>{if(!run||busy)return;setBusy(true);try{setRun(await request<Run>('GET','/action-runs/'+encodeURIComponent(run.id)));}catch(err){setError(err);}finally{setBusy(false);}}
 async function execute():Promise<void>{if(!run||!preview||busy||executionRequested||!mayExecute(action,run,preview,me.user.id)||preview.irreversible&&!ack)return;setBusy(true);setError(null);
  const path='/action-runs/'+encodeURIComponent(run.id);try{const live=await request<Action>('GET','/actions/'+encodeURIComponent(action.id));const actual=await request<Run>('GET',path);
   if(!mayExecute(live,actual,preview,me.user.id)||live.irreversible&&!ack)throw new Error('权限、动作版本或预演状态已变化，请重新预演。');
   setExecutionRequested(true);setConfirm(false);const body:components['schemas']['ExecuteBody']={confirm_irreversible:live.irreversible&&ack};
   setRun(await request<Run>('POST',path+'/execute',{body}));onChanged();
  }catch(err){setError(err);try{setRun(await request<Run>('GET',path));}catch{/* preserve original request error; no write retry */}}finally{setBusy(false);}}
 async function cancel():Promise<void>{if(!run||busy||!canCancel(run,me.user.id,manage))return;setBusy(true);setError(null);try{setRun(await request<Run>('POST','/action-runs/'+encodeURIComponent(run.id)+'/cancel'));setConfirm(false);onChanged();}catch(err){setError(err);}finally{setBusy(false);}}
 const cols=Array.from(new Set((preview?.preview_rows??[]).slice(0,20).flatMap(row=>Object.keys(row))));
 return <Card title="试跑与预演（不执行写回）"><Space direction="vertical" style={{width:'100%'}}>
  {!manage&&!writer&&<Alert type="warning" message="没有当前动作的试演或写权限。"/>}
  {(manage||writer)&&parameters(action.params_schema).map(p=><Space key={p.key} direction="vertical" style={{width:'100%'}}><Typography.Text>{p.label} ({p.kind}) {p.required?'*':''} {p.sensitive&&<Tag>敏感</Tag>}</Typography.Text>
   {p.sensitive?<Input.Password autoComplete="off" aria-label={p.label} value={values[p.key]??''} onChange={e=>invalidate(p.key,e.target.value)} disabled={busy||blocked||run?.status==='running'}/>:
   p.kind==='boolean'?<Select aria-label={p.label} value={values[p.key]??null} allowClear options={[{value:'true',label:'是'},{value:'false',label:'否'}]} onChange={v=>invalidate(p.key,v??undefined)} disabled={busy||blocked||run?.status==='running'}/>:
   <Input aria-label={p.label} placeholder={p.kind==='array'?'JSON 数组':p.kind==='string'?'文本':'数值'} value={values[p.key]??''} onChange={e=>invalidate(p.key,e.target.value)} disabled={busy||blocked||run?.status==='running'}/>}
   <Button size="small" type="link" onClick={()=>invalidate(p.key,undefined)} disabled={busy||blocked||run?.status==='running'}>清除参数</Button></Space>)}
  <Space wrap>{manage&&<Button loading={busy} disabled={blocked||run?.status==='running'||run?.status==='unknown'} onClick={()=>{void propose(true);}}>作者试演（不可执行）</Button>}{writer&&<Button type="primary" loading={busy} disabled={blocked||run?.status==='running'||run?.status==='unknown'} onClick={()=>{void propose(false);}}>预演待确认动作</Button>}</Space>
  {validation&&<Alert type="warning" message={validation}/>}{error!==null&&<RequestError error={error}/>}
  {error instanceof ApiError&&error.code==='action_outcome_unknown'&&<Alert type="error" showIcon message="结果未知，请到目标系统核实结果，不要直接重试。"/>}
  {preview&&run&&<><Typography.Text>运行编号：{run.id}</Typography.Text><Alert type={run.trial?'info':'warning'} message={run.trial?'作者试演：该运行永不执行':preview.summary} description={run.trial?preview.summary:undefined}/>
   <Tag color={run.status==='unknown'?'red':'blue'}>{RUN_STATUS[run.status]??run.status}</Tag>{run.status==='unknown'&&<Alert type="error" showIcon message="结果未知，请到目标系统核实结果，不要直接重试。"/>}
   {!preview.previewable?<Alert type="warning" message="不可预演：执行前无法确认影响范围。"/>:<Typography.Text>预计影响：{preview.affected_rows??'未知'} 行</Typography.Text>}
   {preview.irreversible&&<Alert type="error" message="执行后不可撤回"/>}{preview.preview_truncated&&<Alert type="warning" message="预览结果已截断，仅显示服务端返回的受控预览行。"/>}
   {preview.warnings.map(w=><Alert key={w} type="warning" message={w}/>)}
   {cols.length>0&&<Table size="small" pagination={false} rowKey="key" dataSource={preview.preview_rows.slice(0,20).map((row,index)=>({key:index,row}))} columns={cols.map(col=>({title:col,render:(_:unknown,r:{row:Record<string,unknown>})=>JSON.stringify(r.row[col])??'—'}))}/>}
   <Typography.Text type="secondary">有效期至 {businessTime(preview.expires_at,me.timezone,true)}</Typography.Text>
   {run.affected_rows!==null&&<Typography.Text>实际影响 {run.affected_rows} 行</Typography.Text>}{run.error&&<Alert type="error" message={run.error.message||run.error.code}/>}
   <Space>{!executionRequested&&mayExecute(action,run,preview,me.user.id)&&<Button danger type="primary" onClick={()=>{setAck(false);setConfirm(true);}} disabled={busy}>执行</Button>}{canCancel(run,me.user.id,manage)&&<Button disabled={busy} onClick={()=>{void cancel();}}>取消待确认</Button>}<Button disabled={busy} onClick={()=>{void refresh();}}>刷新状态</Button></Space>
  </>}
  <Modal open={confirm} title="再次确认真实写回" okText="确认执行" cancelText="返回" okButtonProps={{danger:true,disabled:!preview||preview.irreversible&&!ack}} confirmLoading={busy} onCancel={()=>{if(!busy)setConfirm(false);}} onOk={()=>{void execute();}}>
   <Typography.Paragraph>{preview?.summary}</Typography.Paragraph><Alert type="warning" message="确认后会实际执行目标系统写操作。取消待确认只适用于执行前，无法撤回已执行结果。"/>{preview?.irreversible&&<Checkbox checked={ack} onChange={e=>setAck(e.target.checked)}>我确认执行后不可撤回</Checkbox>}
  </Modal>
 </Space></Card>;
}
