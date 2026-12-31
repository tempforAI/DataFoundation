import { Alert, Button, Card, Descriptions, Drawer, Input, Pagination, Popconfirm, Progress, Select, Space, Table, Tag, Typography } from 'antd';
import { useEffect,useLayoutEffect,useRef,useState } from 'react';
import type { ReactElement } from 'react';
import { Link,useSearchParams } from 'react-router';
import { ApiError,request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading,RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { businessTime } from '../../shared/format';
import { safeDownloadPath } from '../sql/model';
import { KIND,STATUS,WORK_CHANGED,safeWorkLink,validId } from './workModel';
import { businessWorkQuery } from './workTimeQuery';
import { inputMinute } from '../../shared/businessDateTime';
import { mineTaskParams,readMineTaskUrl } from './taskListUrl';
import type { MineTaskFilters } from './taskListUrl';
import type { Job,Jobs } from './workModel';
import { useTrackedJob } from './useTrackedJob';
import { ElapsedJob } from './ElapsedJob';

type ExportResponse=components['schemas']['ExportResponse'];
type LinkResponse=components['schemas']['LinkResponse'];
function ExportDownload({id}:{id:string}):ReactElement {
 const info=useRequest<ExportResponse>('/exports/'+encodeURIComponent(id));const [busy,setBusy]=useState(false);const [err,setErr]=useState<unknown>(null);
 async function download():Promise<void>{if(!info.data?.file_available||busy)return;setBusy(true);setErr(null);try{const response=await request<LinkResponse>('POST','/exports/'+encodeURIComponent(id)+'/download-link');const path=safeDownloadPath(response.url,id);if(!path)throw new Error('下载链接无效。');window.location.assign(path);}catch(e){setErr(e);}finally{setBusy(false);}}
 return <Card size="small" title="本人导出结果">{info.error!==null&&<RequestError error={info.error} retry={info.retry}/>} {err!==null&&<RequestError error={err}/>}{info.data&&<Space wrap><Typography.Text>{info.data.status}{info.data.row_count!==null?` · ${info.data.row_count} 行`:''}</Typography.Text>{info.data.truncated&&<Tag color="orange">截断</Tag>}{info.data.error&&<Typography.Text type="danger">{info.data.error.message}</Typography.Text>}{info.data.file_available&&<Button type="primary" disabled={busy} onClick={()=>{void download();}}>一次性下载</Button>}</Space>}<Button type="link" onClick={info.retry}>刷新导出状态</Button></Card>;
}
type CancelConflict={scope:string;jobKey:string;after:number};
type CancelPrompt={scope:string;jobKey:string;generation:number};

function cancelJobKey(job:Job|null,id:string):string|null {
 if(!job||typeof job.id!=='string'||job.id.length!==36||!validId(job.id)
   ||!validId(id)||job.id.toLowerCase()!==id.toLowerCase()
   ||typeof job.kind!=='string'||job.kind.length===0
   ||!job.target||typeof job.target!=='object'||Array.isArray(job.target)
   ||typeof job.target.type!=='string'||job.target.type.length===0
   ||!(job.target.id===null||typeof job.target.id==='string'&&job.target.id.length===36&&validId(job.target.id)))return null;
 return JSON.stringify([job.id.toLowerCase(),job.kind,job.target.type,job.target.id?.toLowerCase()??null]);
}
function refreshedCancelJob(job:Job|null,id:string,conflict:CancelConflict):Job|null {
 if(!job||cancelJobKey(job,id)!==conflict.jobKey||typeof job.cancelable!=='boolean'
   ||!Object.prototype.hasOwnProperty.call(STATUS,job.status))return null;
 if(job.status!=='pending'&&job.status!=='running'&&job.cancelable)return null;
 return job;
}
function TaskDetail({id,changed}:{id:string;changed:()=>void}):ReactElement {
 const {me}=useSession();const detail=useTrackedJob(id);const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);const [latest,setLatest]=useState<Job|null>(null);
 const [conflict,setConflict]=useState<CancelConflict|null>(null);const [cancelGeneration,setCancelGeneration]=useState(0);const [confirmation,setConfirmation]=useState<CancelPrompt|null>(null);
 const scope=JSON.stringify([me.tenant?.id??null,me.user?.id??null,id]);
 const currentConflict=conflict?.scope===scope?conflict:null;
 const refreshed=currentConflict!==null&&detail.error===null&&detail.readSequence>currentConflict.after
   ?refreshedCancelJob(detail.data,id,currentConflict):null;
 const job=currentConflict!==null?refreshed:latest??detail.data;
 const jobKey=cancelJobKey(job,id);const canCancel=job?.cancelable===true&&jobKey!==null;
 const current=useRef({scope,job,jobKey,canCancel});
 const lifecycle=useRef<object|null>(null);const sending=useRef(false);const generation=useRef(0);const prompt=useRef<CancelPrompt|null>(null);
 useLayoutEffect(()=>{const mounted={};lifecycle.current=mounted;return()=>{if(lifecycle.current===mounted)lifecycle.current=null;prompt.current=null;};},[]);
 useLayoutEffect(()=>{current.current={scope,job,jobKey,canCancel};},[scope,job,jobKey,canCancel]);
 const currentConfirmation=confirmation!==null&&canCancel&&confirmation.scope===scope&&confirmation.jobKey===jobKey?confirmation:null;
 if(confirmation!==currentConfirmation)setConfirmation(currentConfirmation);
 useLayoutEffect(()=>{prompt.current=currentConfirmation;},[currentConfirmation]);
 function openCancel(open:boolean,expectedGeneration:number):void {
  if(generation.current!==expectedGeneration)return;
  const observed=current.current;
  setConfirmation(open&&lifecycle.current!==null&&!sending.current&&observed.canCancel&&observed.jobKey!==null
    ?{scope:observed.scope,jobKey:observed.jobKey,generation:expectedGeneration}:null);
 }
 async function cancel(expectedGeneration:number,confirmation:CancelPrompt|null):Promise<void> {
  const observed=current.current;const mounted=lifecycle.current;const job=observed.job;
  if(mounted===null||sending.current||generation.current!==expectedGeneration
    ||confirmation===null||prompt.current!==confirmation||confirmation.generation!==expectedGeneration||confirmation.scope!==observed.scope
    ||confirmation.jobKey!==observed.jobKey||!observed.canCancel||!job)return;
  const operation=++generation.current;prompt.current=null;setConfirmation(null);sending.current=true;setCancelGeneration(operation);setBusy(true);setError(null);setConflict(null);
  const isCurrent=():boolean=>lifecycle.current===mounted&&generation.current===operation&&current.current.scope===confirmation.scope;
  let accepted=false;
  try {
   const current=await request<Job>('POST','/jobs/'+encodeURIComponent(job.id)+'/cancel');
   accepted=true;
   if(!isCurrent())return;
   setLatest(current);changed();detail.retry();window.dispatchEvent(new Event(WORK_CHANGED));
  }catch(err){
   if(!isCurrent())return;
   setError(err);
   if(!accepted&&err instanceof ApiError&&err.status===409&&err.code==='job_not_cancelable'){
    const after=detail.getStartedSequence();
    setLatest(null);setConflict({scope:confirmation.scope,jobKey:confirmation.jobKey,after});
   }
   detail.retry();
  }finally{if(isCurrent()){sending.current=false;setBusy(false);}}
 }
 const conflictMessage=currentConflict===null?null:refreshed===null?'尚未核实当前任务状态，本次取消未受理'
   :refreshed.status==='pending'?'任务仍在排队，本次取消未受理'
   :refreshed.status==='running'?'任务仍在运行，本次取消未受理':'任务已结束，本次取消未受理';
 const conflictNotice=conflictMessage===null?null:<section aria-label="取消结果说明"><Alert type="info" message={conflictMessage}/></section>;
 if(!job&&currentConflict!==null)return <Space direction="vertical" style={{width:'100%'}}>{detail.error!==null&&<RequestError error={detail.error} retry={detail.retry}/>} {error!==null&&<RequestError error={error}/>}
 {conflictNotice}{detail.error===null&&detail.data!==null&&<Button onClick={()=>{setLatest(null);detail.retry();}}>刷新真实状态</Button>}</Space>;
 if(!job)return detail.error!==null?<RequestError error={detail.error} retry={detail.retry}/>:<Loading busy={detail.busy}>正在读取任务</Loading>;
 const link=safeWorkLink(job.result_link);
 const reviewLink=Boolean(me.tenant?.id&&me.user?.id)&&me.features.includes('df.catalog.view')&&me.features.includes('df.dataset.manage')&&typeof job.id==='string'&&validId(job.id)&&validId(id)&&job.id.toLowerCase()===id.toLowerCase()&&job.kind==='ai_catalog'&&job.status==='done'&&job.target.type==='dataset'&&job.target.id!==null&&validId(job.target.id)&&link==='/datasets/'+job.target.id?'/catalog/suggestions?dataset_id='+encodeURIComponent(job.target.id):null;
 return <Space direction="vertical" style={{width:'100%'}}>{detail.error!==null&&<RequestError error={detail.error} retry={detail.retry}/>} {error!==null&&<RequestError error={error}/>} {conflictNotice}
 <Descriptions title={job.kind_label} column={1} items={[{key:'id',label:'任务编号',children:job.id},{key:'status',label:'状态',children:<Tag>{STATUS[job.status]}</Tag>},{key:'target',label:'对象',children:job.target.id?`${job.target.type}:${job.target.id}`:'—'},{key:'attempts',label:'尝试',children:`${job.attempts} / ${job.max_attempts}`},{key:'run',label:'预计运行',children:businessTime(job.run_at,me.timezone,true)},{key:'start',label:'开始',children:job.started_at?businessTime(job.started_at,me.timezone,true):'—'},{key:'finish',label:'结束',children:job.finished_at?businessTime(job.finished_at,me.timezone,true):'—'}]}/>
 {job.progress&&<Space direction="vertical"><Typography.Text>{job.progress.done} / {job.progress.total} {job.progress.unit}</Typography.Text><Progress percent={Math.floor(job.progress.done/job.progress.total*100)}/></Space>}
 {!job.progress&&job.status==='running'&&<ElapsedJob key={job.started_at??''} startedAt={job.started_at}/> }
 {job.last_error&&<Alert type={job.status==='failed'?'error':'info'} message={job.last_error}/>}{link&&<Link to={link}>查看目标对象</Link>}{reviewLink&&<Link to={reviewLink}>查看本表待审建议</Link>}{job.export_id&&validId(job.export_id)&&<ExportDownload id={job.export_id}/>}
 <Space><Button onClick={()=>{setLatest(null);detail.retry();}}>刷新真实状态</Button>{job.cancelable&&<Popconfirm key={cancelGeneration} title="取消该任务？已发生的外部操作不会撤回。" okText="确认取消" cancelText="返回" disabled={busy||!canCancel} open={confirmation!==null&&confirmation.generation===cancelGeneration} onOpenChange={open=>openCancel(open,cancelGeneration)} onConfirm={()=>{void cancel(cancelGeneration,confirmation);}}><Button danger disabled={busy||!canCancel}>取消任务</Button></Popconfirm>}</Space>
 </Space>;
}
function AdminTasks():ReactElement {
 const {me}=useSession();const admin=me.features.includes('df.pipeline.manage')||me.features.includes('df.settings.manage');const [params,setParams]=useSearchParams();const selected=params.get('job');const selectedId=selected&&validId(selected)?selected:null;
 const [draft,setDraft]=useState({mine:true,status:'',kind:'',target:'',start:'',end:''});const [active,setActive]=useState(draft);const [page,setPage]=useState(1);const [validation,setValidation]=useState('');const result=useRequest<Jobs>('/jobs?'+businessWorkQuery(admin?active.mine:true,active.status,active.kind,active.target,active.start,active.end,page,me.timezone));
 const refresh=result.retry;useEffect(()=>{const id=window.setInterval(refresh,15_000);return()=>window.clearInterval(id);},[refresh]);
 function search():void{try{const query=new URLSearchParams(businessWorkQuery(admin?draft.mine:true,draft.status,draft.kind,draft.target,draft.start,draft.end,1,me.timezone));setActive({...draft,start:query.get('from')??'',end:query.get('to')??''});setPage(1);setValidation('');}catch(err){setValidation(err instanceof Error?err.message:'筛选无效。');}}
 return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>任务中心</Typography.Title><Alert type="info" message="默认只显示本人发起的任务。进度由服务端提供；不可取消的任务不显示取消按钮。取消不代表撤回已发生的外部操作。"/>
 <Typography.Paragraph type="secondary">时间筛选与结果均按业务时区 {me.timezone} 显示，开始或结束时间可留空。</Typography.Paragraph>
 <Space wrap>{admin&&<Select aria-label="范围" value={draft.mine?'mine':'all'} options={[{value:'mine',label:'我的任务'},{value:'all',label:'本机构全部任务'}]} onChange={v=>setDraft({...draft,mine:v==='mine'})}/>}
 <Select aria-label="状态" value={draft.status||null} allowClear placeholder="状态" options={Object.entries(STATUS).map(([value,label])=>({value,label}))} onChange={v=>setDraft({...draft,status:v??''})}/><Select aria-label="任务类型" value={draft.kind||null} allowClear placeholder="类型" options={Object.entries(KIND).map(([value,label])=>({value,label}))} onChange={v=>setDraft({...draft,kind:v??''})}/><Input aria-label="对象 UUID" placeholder="对象 UUID" value={draft.target} onChange={e=>setDraft({...draft,target:e.target.value})}/><Input aria-label="开始时间" type="datetime-local" value={draft.start} onChange={e=>setDraft({...draft,start:e.target.value})}/><Input aria-label="结束时间" type="datetime-local" value={draft.end} onChange={e=>setDraft({...draft,end:e.target.value})}/><Button type="primary" onClick={search}>查询任务</Button><Button onClick={refresh}>刷新</Button></Space>
 {validation&&<Alert type="warning" message={validation}/>}{result.error!==null?<RequestError error={result.error} retry={refresh}/>:<Loading busy={result.busy}><Table rowKey="id" size="small" pagination={false} dataSource={result.data?.items??[]} scroll={{x:'max-content'}} columns={[
 {title:'类型',dataIndex:'kind_label'},{title:'对象',render:(_:unknown,j:Job)=>j.target.id?(safeWorkLink(j.result_link)?<Link to={safeWorkLink(j.result_link)??'/tasks'}>{j.target.type}:{j.target.id}</Link>:`${j.target.type}:${j.target.id}`):'—'},
 {title:'状态',render:(_:unknown,j:Job)=><Tag color={j.status==='failed'?'red':j.status==='done'?'green':'default'}>{STATUS[j.status]}</Tag>},
 {title:'进度',render:(_:unknown,j:Job)=>j.progress?`${j.progress.done}/${j.progress.total} ${j.progress.unit}`:'—'},
 {title:'开始',render:(_:unknown,j:Job)=>j.started_at?businessTime(j.started_at,me.timezone,true):'—'},{title:'结束',render:(_:unknown,j:Job)=>j.finished_at?businessTime(j.finished_at,me.timezone,true):'—'},{title:'失败原因',dataIndex:'last_error'},
 {title:'操作',render:(_:unknown,j:Job)=><Button type="link" onClick={()=>setParams({job:j.id})}>{j.cancelable?'详情/取消':'详情'}</Button>}
 ]}/><Pagination current={page} total={result.data?.total??0} pageSize={30} showSizeChanger={false} onChange={setPage}/></Loading>}
 <Drawer title="任务详情" size="large" open={selectedId!==null} onClose={()=>setParams({})}>{selectedId&&<TaskDetail key={JSON.stringify([me.tenant?.id??null,me.user?.id??null,selectedId])} id={selectedId} changed={refresh}/>}</Drawer>
 </Space>;
}

type MineTaskFilterProps = {
 initial:MineTaskFilters;timezone:string;selectedId:string|null;
 apply:(params:URLSearchParams)=>void;
};
function MineTaskFilterForm({initial,timezone,selectedId,apply}:MineTaskFilterProps):ReactElement {
 const [draft,setDraft]=useState(()=>({...initial,start:inputMinute(initial.start,timezone),end:inputMinute(initial.end,timezone)}));
 const [startEdited,setStartEdited]=useState(false);const [endEdited,setEndEdited]=useState(false);const [validation,setValidation]=useState('');
 function search():void {
  try {
   const query=new URLSearchParams(businessWorkQuery(true,draft.status,draft.kind,draft.target,startEdited?draft.start:initial.start,endEdited?draft.end:initial.end,1,timezone));
   const filters={...draft,start:startEdited?query.get('from')??'':initial.start,end:endEdited?query.get('to')??'':initial.end};
   const next=mineTaskParams(filters,1,selectedId,timezone);
   setValidation('');apply(next);
  }catch(err){setValidation(err instanceof Error?err.message:'筛选无效。');}
 }
 return <Space direction="vertical" style={{width:'100%'}}>
 <Space wrap>
 <Select aria-label="状态" value={draft.status||null} allowClear placeholder="状态" options={Object.entries(STATUS).map(([value,label])=>({value,label}))} onChange={v=>setDraft({...draft,status:v??''})}/>
 <Select aria-label="任务类型" value={draft.kind||null} allowClear placeholder="类型" options={Object.entries(KIND).map(([value,label])=>({value,label}))} onChange={v=>setDraft({...draft,kind:v??''})}/>
 <Input aria-label="对象 UUID" placeholder="对象 UUID" value={draft.target} onChange={e=>setDraft({...draft,target:e.target.value})}/>
 <Input aria-label="开始时间" type="datetime-local" value={draft.start} onChange={e=>{setDraft({...draft,start:e.target.value});setStartEdited(true);}}/>
 <Input aria-label="结束时间" type="datetime-local" value={draft.end} onChange={e=>{setDraft({...draft,end:e.target.value});setEndEdited(true);}}/>
 <Button type="primary" onClick={search}>查询任务</Button>
 </Space>{validation&&<Alert type="warning" message={validation}/>}
 </Space>;
}
function MineTasks():ReactElement {
 const {me}=useSession();const [params,setParams]=useSearchParams();
 const route=readMineTaskUrl(params,me.timezone);const enabled=route.ok;
 const result=useRequest<Jobs>(route.ok?'/jobs?'+route.query:null);
 const refresh=result.retry;
 useEffect(()=>{if(!enabled)return;const id=window.setInterval(refresh,15_000);return()=>window.clearInterval(id);},[refresh,enabled]);
 const initial:MineTaskFilters=route.ok?route.filters:{status:'',kind:'',target:'',start:'',end:''};
 const filterKey=route.ok?JSON.stringify([me.timezone,initial]):'invalid:'+params.toString();
 const selectedId=route.ok?route.selectedId:null;
 function selectJob(id:string|null):void {
  if(!route.ok)return;
  const next=new URLSearchParams(params);if(id===null)next.delete('job');else next.set('job',id);setParams(next);
 }
 function selectPage(page:number):void {
  if(!route.ok)return;
  const next=new URLSearchParams(params);if(page===1)next.delete('page');else next.set('page',String(page));setParams(next);
 }
 return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>任务中心</Typography.Title><Alert type="info" message="默认只显示本人发起的任务。进度由服务端提供；不可取消的任务不显示取消按钮。取消不代表撤回已发生的外部操作。"/>
 <Typography.Paragraph type="secondary">时间筛选与结果均按业务时区 {me.timezone} 显示，开始或结束时间可留空。</Typography.Paragraph>
 <MineTaskFilterForm key={filterKey} initial={initial} timezone={me.timezone} selectedId={selectedId} apply={next=>{if(next.toString()!==params.toString())setParams(next);}}/>
 <Button disabled={!enabled} onClick={refresh}>刷新</Button>
 {!route.ok?<Space direction="vertical"><Alert type="warning" message={route.message}/><Button onClick={()=>setParams(new URLSearchParams())}>清除链接筛选</Button></Space>
 :result.error!==null?<RequestError error={result.error} retry={refresh}/>:<Loading busy={result.busy}><Table rowKey="id" size="small" pagination={false} dataSource={result.data?.items??[]} scroll={{x:'max-content'}} columns={[
 {title:'类型',dataIndex:'kind_label'},{title:'对象',render:(_:unknown,j:Job)=>j.target.id?(safeWorkLink(j.result_link)?<Link to={safeWorkLink(j.result_link)??'/tasks'}>{j.target.type}:{j.target.id}</Link>:`${j.target.type}:${j.target.id}`):'—'},
 {title:'状态',render:(_:unknown,j:Job)=><Tag color={j.status==='failed'?'red':j.status==='done'?'green':'default'}>{STATUS[j.status]}</Tag>},
 {title:'进度',render:(_:unknown,j:Job)=>j.progress?`${j.progress.done}/${j.progress.total} ${j.progress.unit}`:'—'},
 {title:'开始',render:(_:unknown,j:Job)=>j.started_at?businessTime(j.started_at,me.timezone,true):'—'},{title:'结束',render:(_:unknown,j:Job)=>j.finished_at?businessTime(j.finished_at,me.timezone,true):'—'},{title:'失败原因',dataIndex:'last_error'},
 {title:'操作',render:(_:unknown,j:Job)=><Button type="link" onClick={()=>selectJob(j.id)}>{j.cancelable?'详情/取消':'详情'}</Button>}
 ]}/><Pagination current={route.page} total={result.data?.total??0} pageSize={30} showSizeChanger={false} onChange={selectPage}/></Loading>}
 <Drawer title="任务详情" size="large" open={selectedId!==null} onClose={()=>selectJob(null)}>{selectedId&&<TaskDetail key={JSON.stringify([me.tenant?.id??null,me.user?.id??null,selectedId])} id={selectedId} changed={refresh}/>}</Drawer>
 </Space>;
}
export function Tasks():ReactElement {
 const {me}=useSession();
 return me.features.includes('df.pipeline.manage')||me.features.includes('df.settings.manage')?<AdminTasks/>:<MineTasks/>;
}
