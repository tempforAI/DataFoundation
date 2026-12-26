import { Alert, Button, Card, Modal, Pagination, Popconfirm, Select, Space, Table, Tag, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { Link,useParams,useNavigate } from 'react-router';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { businessTime } from '../../shared/format';
import { DefinitionForm } from './DefinitionForm';
import { ActionPreviewPanel } from './ActionPreview';
import { inputOf,mayManage,validId } from './model';
import type {Action} from './model';
export function Actions():ReactElement {
 const {me}=useSession();const navigate=useNavigate();const [page,setPage]=useState(1);const [enabled,setEnabled]=useState<string|null>(null);const [agent,setAgent]=useState<string|null>(null);const [create,setCreate]=useState(false);
 const result=useRequest<components['schemas']['ActionsOut']>(`/actions?limit=30&offset=${(page-1)*30}${enabled!==null?'&enabled='+enabled:''}${agent!==null?'&agent_enabled='+agent:''}`);
 return <Space direction="vertical" style={{width:'100%'}}><Typography.Title level={2}>动作</Typography.Title><Space wrap><Link to="/actions/runs">执行记录</Link>{me.features.includes('df.action.manage')&&<Button type="primary" onClick={()=>setCreate(true)}>新建动作</Button>}
  <Select aria-label="启用状态" placeholder="启用状态" allowClear value={enabled} options={[{value:'true',label:'启用'},{value:'false',label:'停用'}]} onChange={v=>{setEnabled(v??null);setPage(1);}}/>
  <Select aria-label="智能体可用" placeholder="智能体可用" allowClear value={agent} options={[{value:'true',label:'是'},{value:'false',label:'否'}]} onChange={v=>{setAgent(v??null);setPage(1);}}/></Space>
  <Card title="可发现动作">{result.error!==null?<RequestError error={result.error} retry={result.retry}/>:<Loading busy={result.busy}><Table rowKey="id" size="small" pagination={false} dataSource={result.data?.items??[]} scroll={{x:'max-content'}} columns={[
   {title:'名称',render:(_:unknown,a:Action)=><Link to={'/actions/'+encodeURIComponent(a.id)}>{a.name}</Link>},{title:'Key',dataIndex:'key'},{title:'目标源',render:(_:unknown,a:Action)=>a.source.name},{title:'类型',render:(_:unknown,a:Action)=>String(a.target.kind??'—')},{title:'启用',render:(_:unknown,a:Action)=><Tag color={a.enabled?'green':'default'}>{a.enabled?'启用':'停用'}</Tag>},{title:'智能体',render:(_:unknown,a:Action)=>a.agent_enabled?'是':'否'},{title:'不可撤回',render:(_:unknown,a:Action)=>a.irreversible?<Tag color="red">不可撤回</Tag>:'否'},{title:'版本',dataIndex:'version'},{title:'负责人',render:(_:unknown,a:Action)=>a.owner.name},
  ]}/><Pagination current={page} pageSize={30} total={result.data?.total??0} onChange={setPage} showSizeChanger={false}/></Loading>}</Card>
  <Modal title="新建动作" open={create} footer={null} onCancel={()=>setCreate(false)} width={760} destroyOnHidden>{create&&<DefinitionForm onClose={()=>setCreate(false)} onSaved={a=>{setCreate(false);void navigate('/actions/'+encodeURIComponent(a.id));}}/>}</Modal>
 </Space>;
}
export function ActionDetail():ReactElement {
 const {id}=useParams();const {me}=useSession();const navigate=useNavigate();const result=useRequest<Action>(validId(id??'')?'/actions/'+encodeURIComponent(id??''):'/actions/00000000-0000-0000-0000-000000000000');
 const [edit,setEdit]=useState(false);const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);const action=result.data;const manage=action!==null&&mayManage(action,me.features);const changed=result.retry;
 async function toggle():Promise<void>{if(!action||!manage||busy||(!action.enabled&&action.enable_ready!==true))return;setBusy(true);setError(null);try{const live=await request<Action>('GET','/actions/'+encodeURIComponent(action.id));if(!mayManage(live,me.features)||live.version!==action.version||live.enabled!==action.enabled||!live.enabled&&live.enable_ready!==true)throw new Error('动作已变化，请刷新后重试。');const body:components['schemas']['Update']={...inputOf(live),enabled:!live.enabled,expected_version:live.version};await request<Action>('PUT','/actions/'+encodeURIComponent(live.id),{body});changed();}catch(err){setError(err);}finally{setBusy(false);}}
 async function remove():Promise<void>{if(!action||!manage||busy)return;setBusy(true);setError(null);try{await request('DELETE','/actions/'+encodeURIComponent(action.id));void navigate('/actions');}catch(err){setError(err);}finally{setBusy(false);}}
 return <Space direction="vertical" size={16} style={{width:'100%'}}><Space><Link to="/actions">返回动作列表</Link><Link to="/actions/runs">执行记录</Link></Space>{result.error!==null?<RequestError error={result.error} retry={result.retry}/>:<Loading busy={result.busy}>
   {action&&<><Typography.Title level={2}>{action.name}</Typography.Title><Space wrap><Tag color={action.enabled?'green':'default'}>{action.enabled?'启用':'停用'}</Tag>{action.irreversible&&<Tag color="red">不可撤回</Tag>}<Typography.Text>版本 {action.version} · 负责人 {action.owner.name} · {businessTime(action.updated_at,me.timezone)}</Typography.Text></Space>
    <Card title="定义"><Typography.Paragraph>{action.description}</Typography.Paragraph><Typography.Text>目标数据源：{action.source.name}</Typography.Text><pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{JSON.stringify({target:action.target,params_schema:action.params_schema},null,2)}</pre><Typography.Paragraph>确认模板：{action.confirm_template}</Typography.Paragraph><Typography.Paragraph>超时：{action.timeout_seconds}s；最大影响行数：{action.max_affected_rows??'未知'}；智能体可用：{action.agent_enabled?'是':'否'}</Typography.Paragraph>{action.warnings.map(w=><Alert key={w} type="warning" message={w==='table_has_triggers'?'目标表有触发器；触发器外部副作用无法撤销。':w}/>)}
    {manage&&<Space wrap><Button disabled={busy} onClick={()=>setEdit(true)}>编辑停用定义</Button><Button type="primary" disabled={busy||!action.enabled&&action.enable_ready!==true} onClick={()=>{void toggle();}}>{action.enabled?'停用':'启用'}</Button><Popconfirm title="删除定义？运行记录仍保留。" onConfirm={()=>{void remove();}}><Button danger disabled={busy}>删除</Button></Popconfirm></Space>}
    {manage&&!action.enabled&&action.enable_ready!==true&&<Alert type="info" message="当前版本与源配置尚未取得成功作者试演证明，不能启用。"/>}{error!==null&&<RequestError error={error}/>}</Card>
    <ActionPreviewPanel key={`${action.id}:${action.version}`} action={action} onChanged={changed}/>
    <Modal title="编辑动作定义" open={edit} footer={null} width={760} onCancel={()=>setEdit(false)} destroyOnHidden>{edit&&<DefinitionForm action={action} onClose={()=>setEdit(false)} onSaved={()=>{setEdit(false);changed();}}/>}</Modal>
   </>}
  </Loading>}</Space>;
}
