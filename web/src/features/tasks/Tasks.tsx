import { Alert, Button, Card, Descriptions, Drawer, Input, Pagination, Popconfirm, Progress, Select, Space, Table, Tag, Typography } from 'antd';
import { useEffect,useState } from 'react';
import type { ReactElement } from 'react';
import { Link,useSearchParams } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading,RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { businessTime } from '../../shared/format';
import { safeDownloadPath } from '../sql/model';
import { KIND,STATUS,WORK_CHANGED,safeWorkLink,validId } from './workModel';
import { businessWorkQuery } from './workTimeQuery';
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
function TaskDetail({id,changed}:{id:string;changed:()=>void}):ReactElement {
 const {me}=useSession();const detail=useTrackedJob(id);const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);const [latest,setLatest]=useState<Job|null>(null);const job=latest??detail.data;
 async function cancel():Promise<void>{if(!job?.cancelable||busy)return;setBusy(true);setError(null);try{const current=await request<Job>('POST','/jobs/'+encodeURIComponent(job.id)+'/cancel');setLatest(current);changed();detail.retry();window.dispatchEvent(new Event(WORK_CHANGED));}catch(err){setError(err);detail.retry();}finally{setBusy(false);}}
 if(!job)return detail.error!==null?<RequestError error={detail.error} retry={detail.retry}/>:<Loading busy={detail.busy}>正在读取任务</Loading>;
 const link=safeWorkLink(job.result_link);
 const reviewLink=Boolean(me.tenant?.id&&me.user?.id)&&me.features.includes('df.catalog.view')&&me.features.includes('df.dataset.manage')&&typeof job.id==='string'&&validId(job.id)&&validId(id)&&job.id.toLowerCase()===id.toLowerCase()&&job.kind==='ai_catalog'&&job.status==='done'&&job.target.type==='dataset'&&job.target.id!==null&&validId(job.target.id)&&link==='/datasets/'+job.target.id?'/catalog/suggestions?dataset_id='+encodeURIComponent(job.target.id):null;
 return <Space direction="vertical" style={{width:'100%'}}>{detail.error!==null&&<RequestError error={detail.error} retry={detail.retry}/>} {error!==null&&<RequestError error={error}/>}
 <Descriptions title={job.kind_label} column={1} items={[{key:'id',label:'任务编号',children:job.id},{key:'status',label:'状态',children:<Tag>{STATUS[job.status]}</Tag>},{key:'target',label:'对象',children:job.target.id?`${job.target.type}:${job.target.id}`:'—'},{key:'attempts',label:'尝试',children:`${job.attempts} / ${job.max_attempts}`},{key:'run',label:'预计运行',children:businessTime(job.run_at,me.timezone,true)},{key:'start',label:'开始',children:job.started_at?businessTime(job.started_at,me.timezone,true):'—'},{key:'finish',label:'结束',children:job.finished_at?businessTime(job.finished_at,me.timezone,true):'—'}]}/>
 {job.progress&&<Space direction="vertical"><Typography.Text>{job.progress.done} / {job.progress.total} {job.progress.unit}</Typography.Text><Progress percent={Math.floor(job.progress.done/job.progress.total*100)}/></Space>}
 {!job.progress&&job.status==='running'&&<ElapsedJob key={job.started_at??''} startedAt={job.started_at}/> }
 {job.last_error&&<Alert type={job.status==='failed'?'error':'info'} message={job.last_error}/>}{link&&<Link to={link}>查看目标对象</Link>}{reviewLink&&<Link to={reviewLink}>查看本表待审建议</Link>}{job.export_id&&validId(job.export_id)&&<ExportDownload id={job.export_id}/>}
 <Space><Button onClick={()=>{setLatest(null);detail.retry();}}>刷新真实状态</Button>{job.cancelable&&<Popconfirm title="取消该任务？已发生的外部操作不会撤回。" okText="确认取消" cancelText="返回" onConfirm={()=>{void cancel();}}><Button danger disabled={busy}>取消任务</Button></Popconfirm>}</Space>
 </Space>;
}
export function Tasks():ReactElement {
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
