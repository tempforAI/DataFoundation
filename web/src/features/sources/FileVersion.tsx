import { Alert, Button, Card, Checkbox, Input, List, Space, Tag, Typography } from 'antd';
import { useEffect, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useParams } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';

type FileVersionResult=components['schemas']['FileVersionResponse'];
type Choice=components['schemas']['SheetChoice'];
import type { Source } from './types';
export function FileVersion(): ReactElement {
  const {id=''}=useParams();
  const {me}=useSession();
  const result=useRequest<FileVersionResult>('/file-versions/'+encodeURIComponent(id));
  const sourceId=result.data?.source_id;
  // The route itself always checks real source manage; a read-only source may view parse metadata.
  const source=useRequest<Source>(sourceId?'/sources/'+encodeURIComponent(sourceId):null);
  const [choices,setChoices]=useState<Record<string,string>>({});
  const [error,setError]=useState<unknown>(null);
  const [busy,setBusy]=useState(false);
  const [queued,setQueued]=useState<string|null>(null);
  const file=result.data;
  const manages=Boolean(sourceId&&source.data&&me.features.includes('df.source.manage')&&source.data.my_actions?.includes('manage'));
  const retry=result.retry;
  const status=file?.status;
  useEffect(()=>{if(!status||!['uploaded','pending','parsing','landing'].includes(status))return;const t=window.setInterval(retry,2000);return()=>window.clearInterval(t);},[status,retry]);
  const selected:Choice[]=Object.entries(choices).filter(([,v])=>v.trim()).map(([name,table_name])=>({name,table_name}));
  async function land():Promise<void>{
    if(!selected.length||busy||queued||!manages||!me.deployment.worker)return;
    setBusy(true);setError(null);
    try {const job=await request<components['schemas']['JobResponse']>('POST','/file-versions/'+encodeURIComponent(id)+'/land',{body:{sheets:selected,write_mode:'replace'}});setQueued(job.job_id);retry();}
    catch(err){setError(err);}finally{setBusy(false);}
  }
  return <Space direction="vertical" style={{width:'100%'}}>
    {sourceId&&<Link to={'/sources/'+encodeURIComponent(sourceId)}>返回数据源</Link>}
    <Typography.Title level={2}>文件解析与落地</Typography.Title>
    {result.error!==null&&<RequestError error={result.error} retry={retry}/>}
    {error!==null&&<RequestError error={error}/>}
    <Loading busy={result.busy}>{file&&<>
      <Card title={file.file_name}><Space wrap><Tag>{file.status}</Tag><Typography.Text>{file.format??'待识别'} · {file.size_bytes} 字节</Typography.Text>{file.format==='csv'&&typeof file.encoding==='string'&&file.encoding.trim()!==''&&<Typography.Text>编码：{file.encoding}</Typography.Text>}<Button onClick={retry}>刷新</Button></Space></Card>
      {file.error_code&&<Alert type="warning" message={'解析未完成：'+file.error_code}/>}
      {queued&&<Alert type="success" message="已提交落地任务，后台执行中" description={'任务编号：'+queued}/>}
      <Card title="工作表结构"><List dataSource={file.sheets} renderItem={(sheet)=>{
        const name=typeof sheet.name==='string'?sheet.name:'';
        if(!name)return null;
        const available=sheet.selected===true||Array.isArray(sheet.columns);
        const columns=Array.isArray(sheet.columns)?sheet.columns:[];
        return <List.Item><Space direction="vertical" style={{width:'100%'}}>
          <Space><Typography.Text strong>{name}</Typography.Text>{sheet.hidden===true&&<Tag>隐藏工作表</Tag>}{typeof sheet.rows==='number'&&<Tag>{sheet.rows} 行</Tag>}{typeof sheet.cols==='number'&&Number.isSafeInteger(sheet.cols)&&sheet.cols>=0&&<Tag>{sheet.cols} 列</Tag>}</Space>
          <Space wrap>{columns.flatMap((col:unknown)=>{
            if(typeof col!=='object'||col===null||!('name' in col)||typeof col.name!=='string')return [];
            const logicalType='logical_type' in col&&typeof col.logical_type==='string'&&col.logical_type
              ?col.logical_type:'type' in col&&typeof col.type==='string'?col.type:'';
            return [<Tag key={col.name}>{col.name}{logicalType&&' · '+logicalType}</Tag>];
          })}</Space>
          {manages&&file.status==='ready'&&available&&<Space><Checkbox checked={Object.hasOwn(choices,name)} onChange={e=>setChoices(old=>{return e.target.checked?{...old,[name]:''}:Object.fromEntries(Object.entries(old).filter(([key])=>key!==name));})}>选择落地</Checkbox>
          {Object.hasOwn(choices,name)&&<Input aria-label={'逻辑表名 '+name} value={choices[name]} placeholder="逻辑表名（例如 orders）" onChange={e=>setChoices(old=>({...old,[name]:e.target.value}))}/>}</Space>}
        </Space></List.Item>;
      }}/></Card>
      {manages&&file.status==='ready'&&<Button type="primary" disabled={!selected.length||!me.deployment.worker||busy||queued!==null} loading={busy} onClick={()=>{void land();}}>确认落地</Button>}
    </>}</Loading>
  </Space>;
}
