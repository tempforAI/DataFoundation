import { Alert, Button, Drawer, Input, Pagination, Popconfirm, Select, Space, Table, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading,RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { businessTime } from '../../shared/format';
import { businessDateTime, inputMinute } from '../../shared/businessDateTime';
import { canCancel,mayManage,RUN_STATUS,validId } from './model';
import type { Action,Run } from './model';
export function ActionRuns():ReactElement {
 const {me}=useSession();const [filter,setFilter]=useState({action_id:'',status:'',channel:'',turn_id:'',from:'',to:''});const [active,setActive]=useState(filter);const [page,setPage]=useState(1);const [validation,setValidation]=useState('');const [run,setRun]=useState<Run|null>(null);const [action,setAction]=useState<Action|null>(null);const [error,setError]=useState<unknown>(null);const [busy,setBusy]=useState(false);const ctrl=useRef<AbortController|null>(null);
 const query=new URLSearchParams({limit:'30',offset:String((page-1)*30)});for(const [key,value] of Object.entries(active)){if(value)query.set(key,value);}
 const result=useRequest<components['schemas']['RunsOut']>('/action-runs?'+query.toString());
 useEffect(()=>()=>ctrl.current?.abort(),[]);
 function search():void {
  if((filter.action_id&&!validId(filter.action_id))||(filter.turn_id&&!validId(filter.turn_id))){setValidation('请检查 UUID 和时间范围。');return;}
  try {
    const next={...filter};
    if(next.from||next.to){
      const clock=businessDateTime(me.timezone);
      if(next.from)next.from=clock.parse(next.from);
      if(next.to)next.to=clock.parse(next.to);
      if(next.from&&next.to&&Date.parse(next.from)>=Date.parse(next.to))throw new Error('请检查 UUID 和时间范围。');
    }
    setValidation('');setFilter(next);setActive(next);setPage(1);
  }catch(err){setValidation(err instanceof Error?err.message:'请检查 UUID 和时间范围。');}
 }
 async function show(row:Run):Promise<void>{ctrl.current?.abort();const ctl=new AbortController();ctrl.current=ctl;setRun(null);setAction(null);setBusy(true);setError(null);try{const actual=await request<Run>('GET','/action-runs/'+encodeURIComponent(row.id),{signal:ctl.signal});if(!ctl.signal.aborted)setRun(actual);if(actual.requested_by.id!==me.user.id&&me.features.includes('df.action.manage')){try{const value=await request<Action>('GET','/actions/'+encodeURIComponent(actual.action.id),{signal:ctl.signal});if(!ctl.signal.aborted)setAction(value);}catch{/* deleted or undiscoverable action: no scope authority */}}}catch(err){if(!ctl.signal.aborted)setError(err);}finally{if(!ctl.signal.aborted)setBusy(false);}}
 async function cancel():Promise<void>{if(!run||busy||!canCancel(run,me.user.id,action!==null&&mayManage(action,me.features)))return;setBusy(true);setError(null);try{setRun(await request<Run>('POST','/action-runs/'+encodeURIComponent(run.id)+'/cancel'));result.retry();}catch(err){setError(err);}finally{setBusy(false);}}
 return <Space direction="vertical" style={{width:'100%'}}><Typography.Title level={2}>动作执行记录</Typography.Title><Link to="/actions">返回动作定义</Link><Alert type="info" message="记录页只展示实际运行状态。待确认操作可取消；真实执行必须从当前动作预演及二次确认页面发起。"/>
  <Typography.Paragraph type="secondary">时间筛选与结果均按业务时区 {me.timezone} 显示，开始或结束时间可留空。</Typography.Paragraph>
  <Space wrap><Input aria-label="动作 UUID" placeholder="动作 UUID" value={filter.action_id} onChange={e=>setFilter({...filter,action_id:e.target.value})}/><Select aria-label="状态" placeholder="状态" allowClear value={filter.status||null} options={Object.entries(RUN_STATUS).map(([value,label])=>({value,label}))} onChange={v=>setFilter({...filter,status:v??''})}/>
   <Select aria-label="渠道" placeholder="渠道" allowClear value={filter.channel||null} options={[{value:'web',label:'页面'},{value:'agent',label:'智能体'}]} onChange={v=>setFilter({...filter,channel:v??''})}/><Input aria-label="回合 UUID" placeholder="回合 UUID" value={filter.turn_id} onChange={e=>setFilter({...filter,turn_id:e.target.value})}/><Input aria-label="开始时间" type="datetime-local" value={inputMinute(filter.from,me.timezone)} onChange={e=>setFilter({...filter,from:e.target.value})}/><Input aria-label="结束时间" type="datetime-local" value={inputMinute(filter.to,me.timezone)} onChange={e=>setFilter({...filter,to:e.target.value})}/><Button type="primary" onClick={search}>查询</Button><Button onClick={result.retry}>刷新</Button></Space>
  {validation&&<Alert type="warning" message={validation}/>}{error!==null&&<RequestError error={error}/>}{result.error!==null?<RequestError error={result.error} retry={result.retry}/>:<Loading busy={result.busy}>
  {result.data?.items.some(row=>row.status==='unknown')&&<Alert type="error" showIcon message="本页存在结果未知的运行，请到目标系统核实结果，不要直接重试。"/>}
  <Table rowKey="id" size="small" pagination={false} dataSource={result.data?.items??[]} scroll={{x:'max-content'}} columns={[
   {title:'动作',render:(_:unknown,row:Run)=>row.action.name},{title:'状态',render:(_:unknown,row:Run)=><Tag color={row.status==='unknown'?'red':row.status==='succeeded'?'green':'default'}>{RUN_STATUS[row.status]??row.status}</Tag>},{title:'发起人',render:(_:unknown,row:Run)=>row.requested_by.name||row.requested_by.id},{title:'确认人',render:(_:unknown,row:Run)=>row.confirmed_by?.name??'—'},{title:'渠道',dataIndex:'channel'},{title:'试聊/试演',render:(_:unknown,row:Run)=>row.trial?'是':'否'},{title:'变更单号',dataIndex:'external_ref'},{title:'回合',dataIndex:'turn_id'},{title:'创建',render:(_:unknown,row:Run)=>businessTime(row.created_at,me.timezone,true)},{title:'完成',render:(_:unknown,row:Run)=>row.finished_at?businessTime(row.finished_at,me.timezone,true):'—'},{title:'详情',render:(_:unknown,row:Run)=><Button type="link" onClick={()=>{void show(row);}}>详情</Button>},
  ]}/><Pagination current={page} total={result.data?.total??0} pageSize={30} showSizeChanger={false} onChange={setPage}/></Loading>}
  <Drawer open={run!==null} title="执行记录详情" size="large" onClose={()=>{ctrl.current?.abort();setRun(null);setAction(null);setBusy(false);}}>{run&&<Space direction="vertical" style={{width:'100%'}}><Typography.Text>编号：{run.id}</Typography.Text><Tag color={run.status==='unknown'?'red':'blue'}>{RUN_STATUS[run.status]??run.status}</Tag>{run.status==='unknown'&&<Alert type="error" message="结果未知，请到目标系统核实结果，不要直接重试。"/>}{run.trial&&<Alert type="info" message="试聊/作者试演运行，不会执行真实写操作。"/>}<Typography.Text>参数（服务端掩码）</Typography.Text><pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{JSON.stringify(run.params_masked,null,2)}</pre><Typography.Text>预计影响 {run.preview_affected_rows??'未知'}；实际影响 {run.affected_rows??'未知'}</Typography.Text><Typography.Text>有效期至 {businessTime(run.expires_at,me.timezone,true)}</Typography.Text><Typography.Text>开始时间 {run.started_at?businessTime(run.started_at,me.timezone,true):'—'}；完成 {run.finished_at?businessTime(run.finished_at,me.timezone,true):'—'}</Typography.Text>{run.error&&<Alert type="error" message={run.error.message||run.error.code}/>}<Space><Button disabled={busy} onClick={()=>{void show(run);}}>刷新真实状态</Button>{canCancel(run,me.user.id,action!==null&&mayManage(action,me.features))&&<Popconfirm title="取消待确认？不会撤回已执行结果。" onConfirm={()=>{void cancel();}}><Button disabled={busy}>取消待确认</Button></Popconfirm>}</Space></Space>}</Drawer>
 </Space>;
}
