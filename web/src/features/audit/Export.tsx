import { Alert, Button, Card, Popconfirm, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { RequestError } from '../../shared/RequestState';
import { safeDownloadPath } from '../sql/model';

type AccessExport=components['schemas']['AccessExport'];
type OperationExport=components['schemas']['OperationExport'];
type ExportResponse=components['schemas']['ExportResponse'];
type LinkResponse=components['schemas']['LinkResponse'];
export function exportInput(kind:'access'|'operations',format:'csv'|'xlsx',query:string):AccessExport|OperationExport {
 const params=new URLSearchParams(query);const from=params.get('from'),to=params.get('to');if(!from||!to)throw new Error('缺少审计时间范围。');
 const filters={from,to};
 if(kind==='access')return {kind,format,filters:{...filters,...Object.fromEntries(['principal_kind','principal_id','channel','origin','dataset_id','status','error_code','turn_id','request_id'].flatMap(key=>params.has(key)?[[key,params.get(key)]]:[]))}};
 return {kind,format,filters:{...filters,...Object.fromEntries(['actor_id','action','target','outcome'].flatMap(key=>params.has(key)?[[key,params.get(key)]]:[]))}};
}
export function AuditExportControl({kind,query}:{kind:'access'|'operations';query:string}): ReactElement {
 const [job,setJob]=useState<ExportResponse|null>(null);const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);
 async function submit(format:'csv'|'xlsx'):Promise<void>{if(busy)return;setBusy(true);setError(null);try{const body=exportInput(kind,format,query);setJob(await request<ExportResponse>('POST','/audit/exports',{body}));}catch(err){setError(err);}finally{setBusy(false);}}
 async function refresh():Promise<void>{if(!job||busy)return;setBusy(true);setError(null);try{setJob(await request<ExportResponse>('GET','/exports/'+encodeURIComponent(job.id)));}catch(err){setError(err);}finally{setBusy(false);}}
 async function download():Promise<void>{if(!job?.file_available||busy)return;setBusy(true);setError(null);try{const link=await request<LinkResponse>('POST','/exports/'+encodeURIComponent(job.id)+'/download-link');const path=safeDownloadPath(link.url,job.id);if(!path)throw new Error('下载链接无效。');window.location.assign(path);}catch(err){setError(err);}finally{setBusy(false);}}
 return <Card size="small" title="导出当前筛选结果"><Space direction="vertical" style={{width:'100%'}}><Typography.Text type="secondary">导出当前已应用的筛选条件（不包含分页、SQL 原文、任意工具参数或隐藏列）。本次导出将被记录，且只允许当前发起人会话一次下载。</Typography.Text>
 <Space>{(['csv','xlsx'] as const).map(format=><Popconfirm key={format} okText="确认导出" cancelText="返回" title="确认导出当前审计筛选结果？本次导出将被记录。" onConfirm={()=>{void submit(format);}}><Button disabled={busy}>导出 {format==='csv'?'CSV':'Excel'}</Button></Popconfirm>)}</Space>
 {error!==null&&<RequestError error={error}/>}{job&&<><Typography.Text>任务 {job.id} · {job.status}</Typography.Text>{job.status==='succeeded'&&job.row_count!==null&&<Typography.Text>实际导出 {job.row_count} 行</Typography.Text>}{job.truncated&&<Alert type="warning" message="导出结果触及服务端限制，文件已截断。"/>}{job.error&&<Alert type="error" message={job.error.message}/>}<Space><Button disabled={busy} onClick={()=>{void refresh();}}>刷新状态</Button>{job.file_available&&<Button disabled={busy} type="primary" onClick={()=>{void download();}}>一次性下载</Button>}</Space></>}
 </Space></Card>;
}
