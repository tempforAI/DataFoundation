import { Alert, Button, Checkbox, List, Pagination, Space, Tag, Typography } from 'antd';
import { useEffect,useState } from 'react';
import type { ReactElement } from 'react';
import { useLocation,useNavigate,useSearchParams } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading,RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { WORK_CHANGED,safeWorkLink } from '../tasks/workModel';
import type { Notification,Notifications as Page } from '../tasks/workModel';
const LABEL:Record<string,string>={schema_drift:'结构漂移',quality_alert:'质量告警',quality_recovered:'质量恢复',job_failed:'任务失败',subscription:'订阅',export_ready:'导出完成',system:'系统通知'};
export function Notifications():ReactElement {
 const {me}=useSession();const navigate=useNavigate();const location=useLocation();const [params,setParams]=useSearchParams();const unread=params.get('unread')==='true';
 const requestedOffset=Number(params.get('offset')??'0');const offset=Number.isSafeInteger(requestedOffset)&&requestedOffset>=0?Math.min(99990,Math.floor(requestedOffset/30)*30):0;const page=offset/30+1;
 const [selection,setSelection]=useState<{key:string;ids:string[]}>({key:location.key,ids:[]});const selected=selection.key===location.key?selection.ids:[];
 if(selection.key!==location.key)setSelection({key:location.key,ids:[]});
 const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);
 const result=useRequest<Page>(`/notifications?unread=${unread}&limit=30&offset=${(page-1)*30}`);const refresh=result.retry;
 useEffect(()=>{const timer=window.setInterval(refresh,60_000);return()=>window.clearInterval(timer);},[refresh]);
 function setSelected(value:string[]|((previous:string[])=>string[])):void{setSelection(previous=>({key:location.key,ids:typeof value==='function'?value(previous.key===location.key?previous.ids:[]):value}));}
 async function read(body:components['schemas']['ReadInput'],after?:string|null):Promise<void>{if(busy)return;setBusy(true);setError(null);try{await request('POST','/notifications/read',{body});setSelected([]);refresh();window.dispatchEvent(new Event(WORK_CHANGED));if(after)void navigate(after);}catch(err){setError(err);}finally{setBusy(false);}}
 function open(note:Notification):void {const link=safeWorkLink(note.link);if(!note.read)void read({ids:[note.id]},link);else if(link)void navigate(link);}
 function filterUnread(value:boolean):void{const next=new URLSearchParams(params);if(value)next.set('unread','true');else next.delete('unread');next.delete('offset');setSelected([]);setParams(next);}
 function changePage(value:number):void{const next=new URLSearchParams(params);const nextOffset=Number.isSafeInteger(value)&&value>0?Math.min(99990,(value-1)*30):0;if(nextOffset)next.set('offset',String(nextOffset));else next.delete('offset');setSelected([]);setParams(next);}
 const selectedOnPage=selected.filter(id=>result.data?.items.some(n=>n.id===id&&!n.read));
 return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>通知中心</Typography.Title>
 <Space wrap><Typography.Text>{result.data===null?'未读数暂不可用':`未读 ${result.data.unread_count}`}</Typography.Text><Checkbox checked={unread} onChange={e=>filterUnread(e.target.checked)}>只看未读</Checkbox><Button onClick={()=>{void read({all:true});}} disabled={busy||result.data===null||result.data.unread_count===0}>全部已读</Button><Button onClick={()=>{void read({ids:selectedOnPage});}} disabled={busy||selectedOnPage.length===0}>选中标为已读</Button><Button onClick={refresh}>刷新</Button></Space>
 {error!==null&&<RequestError error={error}/>}{result.error!==null?<RequestError error={result.error} retry={refresh}/>:<Loading busy={result.busy}><List dataSource={result.data?.items??[]} locale={{emptyText:'没有通知'}} renderItem={note=><List.Item actions={[<Button key="read" type="link" disabled={busy||note.read&&!safeWorkLink(note.link)} onClick={()=>open(note)}>{safeWorkLink(note.link)?'查看对象':'标为已读'}</Button>]}><Space align="start"><Checkbox aria-label={`选择通知 ${note.id}`} checked={selected.includes(note.id)} disabled={note.read||busy} onChange={e=>setSelected(prev=>e.target.checked?[...prev,note.id]:prev.filter(v=>v!==note.id))}/><Space direction="vertical"><Space><Tag color={note.read?'default':'blue'}>{note.read?'已读':'未读'}</Tag><Tag>{LABEL[note.kind]??'通知'}</Tag><Typography.Text strong={!note.read}>{note.title}</Typography.Text></Space><Typography.Paragraph style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',margin:0}}>{note.body}</Typography.Paragraph><Typography.Text type="secondary">{businessTime(note.created_at,me.timezone,true)}</Typography.Text></Space></Space></List.Item>}/><Pagination current={page} pageSize={30} total={result.data?.total??0} showSizeChanger={false} onChange={changePage}/></Loading>}
 {result.data?.unread_count===0&&<Alert type="info" message="当前没有未读通知。"/>}
 </Space>;
}
