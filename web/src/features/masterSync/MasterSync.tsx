import { Alert, Button, Card, Modal, Pagination, Space, Table, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate, useParams } from 'react-router';
import { ApiError, request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { MappingForm } from './MappingForm';
import { activeRun, disableCronInput, editable, problemsPath, validId } from './model';
import type { Capabilities, Mapping, Run } from './model';

function WorkerNotice({ capability }: {capability:Capabilities|null}):ReactElement{
  const manual=capability?.manual===true;
  const cron=manual&&capability?.cron===true;
  return <Alert type={manual?'info':'warning'} showIcon
    message={cron?'已报告手动与周期同步执行器；保存计划不代表运行完成。':manual?'已报告手动执行器；周期调度当前不可用。':'当前未报告可用手动执行器；可查看记录或停用现有周期配置。'}
    description="仅支持已登记小型文件快照；服务端执行时仍重新核验权限和执行器。"/>;
}
function WriteError({error}:{error:unknown}):ReactElement{
  return <>{error instanceof ApiError&&error.code==='worker_required'&&<Alert type="warning" message="专用执行器当前不可用，未接受此操作。"/>}{error instanceof ApiError&&error.code==='master_sync_running'&&<Alert type="warning" message="映射正在运行，无法安全执行此变更；请刷新后重试。"/>}<RequestError error={error}/></>;
}
export function MasterSync():ReactElement{
  const {me}=useSession();const nav=useNavigate();const [page,setPage]=useState(1);
  const [create,setCreate]=useState(false);
  const feature=me.features.includes('df.master_sync.manage');
  const caps=useRequest<Capabilities>(feature?'/master-syncs/capabilities':null);
  const write=feature&&caps.data?.manual===true;
  const cron=write&&caps.data?.cron===true;
  const list=useRequest<components['schemas']['MasterSyncList']>(feature?'/master-syncs?limit=30&offset='+((page-1)*30):null);
  return <Space direction="vertical" style={{width:'100%'}} size={16}>
    <Typography.Title level={2}>主数据同步</Typography.Title><WorkerNotice capability={caps.data}/>
    {feature&&<Space><Button type="primary" disabled={!write} onClick={()=>setCreate(true)}>{cron?'新建映射':'新建手动映射'}</Button><Button onClick={()=>{list.retry();caps.retry();}}>刷新映射列表</Button></Space>}
    {caps.error!==null&&<RequestError error={caps.error} retry={caps.retry}/>}
    {list.error!==null&&<RequestError error={list.error} retry={list.retry}/>}
    <Table<Mapping> rowKey="id" loading={list.busy} pagination={false} dataSource={list.data?.items??[]} columns={[
      {title:'名称',render:(_,m)=><Link to={'/master-sync/'+encodeURIComponent(m.id)}>{m.name}</Link>},
      {title:'Key',dataIndex:'key'}, {title:'目标对象',dataIndex:'object_type'},
      {title:'启用状态',render:(_,m)=><Tag>{m.enabled?'已启用':'已停用'}</Tag>},
      {title:'映射状态',dataIndex:'state'},{title:'运行方式',render:(_,m)=>m.schedule.type==='cron'?'周期':'手动'},
      {title:'最近运行',render:(_,m)=>m.last_run?.status??'—'},
      {title:'更新',render:(_,m)=>businessTime(m.updated_at,me.timezone)}
    ]}/>
    <Pagination current={page} pageSize={30} total={list.data?.total??0} showSizeChanger={false} onChange={setPage}/>
    <Modal title={cron?"新建映射":"新建手动映射"} open={create} footer={null} width={760} destroyOnHidden onCancel={()=>setCreate(false)}>
      {create&&<MappingForm onClose={()=>setCreate(false)} onSaved={m=>{setCreate(false);void nav('/master-sync/'+encodeURIComponent(m.id));}}/>}
    </Modal>
  </Space>;
}
export function MasterSyncDetail():ReactElement{
  const {id=''}=useParams();return <MasterSyncDetailBody key={id} id={id}/>;
}
function MasterSyncDetailBody({id}:{id:string}):ReactElement{
  const {me}=useSession();const nav=useNavigate();
  const feature=me.features.includes('df.master_sync.manage');
  const caps=useRequest<Capabilities>(feature?'/master-syncs/capabilities':null);
  const write=feature&&caps.data?.manual===true;
  const cron=write&&caps.data?.cron===true;
  const path=feature&&validId(id)?'/master-syncs/'+encodeURIComponent(id):null;
  const detail=useRequest<Mapping>(path);const [page,setPage]=useState(1);
  const runs=useRequest<components['schemas']['RunList']>(path?path+'/runs?limit=30&offset='+((page-1)*30):null);
  const [edit,setEdit]=useState(false);const [confirm,setConfirm]=useState<{kind:'run'|'full'|'delete'|'disable';updatedAt:string}|null>(null);
  const [busy,setBusy]=useState(false);const lock=useRef(false);const mounted=useRef(false);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);const [error,setError]=useState<unknown>(null);
  const [queued,setQueued]=useState<components['schemas']['RunCreatedOut']|null>(null);
  const mapping=detail.data;
  const running=activeRun(mapping?.last_run)||Boolean(runs.data?.items.some(activeRun))||
    Boolean(queued&&!runs.data?.items.some(r=>r.id===queued.run_id&&!activeRun(r)));
  const canMutate=write&&page===1&&runs.data!==null&&runs.error===null;
  const canStop=feature&&mapping?.schedule.type==='cron'&&mapping.enabled;
  const canEdit=canMutate&&(!mapping||mapping.schedule.type!=='cron'||cron);
  function refresh():void{detail.retry();runs.retry();caps.retry();}
  async function mutate():Promise<void>{
    if(!confirm||!mapping||!path||lock.current||mapping.updated_at!==confirm.updatedAt)return;
    if(confirm.kind==='disable'?!canStop:!canMutate||running)return;
    lock.current=true;setBusy(true);setError(null);
    try{
      if(confirm.kind==='disable'){
        const actual=await request<Mapping>('PUT',path,{body:disableCronInput(mapping)});
        if(actual.id!==mapping.id||actual.enabled!==false)throw new Error('服务端未确认停用，请刷新核对。');
        if(mounted.current){setQueued(null);refresh();}
      }else if(confirm.kind==='delete'){
        const target=mapping.schedule.type==='cron'?path+'?if_updated_at='+encodeURIComponent(confirm.updatedAt):path;
        await request<undefined>('DELETE',target);if(mounted.current)void nav('/master-sync',{replace:true});
      }else{
        if(!mapping.enabled||mapping.state!=='ok')return;
        const body:components['schemas']['RunInput']={full:confirm.kind==='full'};
        const actual=await request<components['schemas']['RunCreatedOut']>('POST',path+'/run',{body});
        if(mounted.current){setQueued(actual);setPage(1);refresh();}
      }
      if(mounted.current)setConfirm(null);
    }catch(err){if(mounted.current)setError(err);}finally{lock.current=false;if(mounted.current)setBusy(false);}
  }
  return <Space direction="vertical" style={{width:'100%'}} size={16}>
    <Link to="/master-sync">返回主数据同步</Link><WorkerNotice capability={caps.data}/>
    {caps.error!==null&&<RequestError error={caps.error} retry={caps.retry}/>}
    {!path&&<Alert type="error" message="无效映射或无页面权限。"/>}
    {detail.error!==null&&<RequestError error={detail.error} retry={detail.retry}/>}
    <Loading busy={detail.busy}>{mapping&&<Card title={mapping.name}>
      <Space direction="vertical">
        <Typography.Text>映射 key：{mapping.key} · 目标对象：{mapping.object_type}</Typography.Text>
        <Typography.Text>源数据集：{mapping.source_dataset_id}</Typography.Text>
        <Typography.Text>负责人：{mapping.owner_id} · 更新：{businessTime(mapping.updated_at,me.timezone)}</Typography.Text>
        <Typography.Text>状态：{mapping.state} · {mapping.enabled?'启用':'停用'} · {mapping.schedule.type==='manual'?'手动':'周期配置'}</Typography.Text>
        {mapping.schedule.type==='cron'&&<Typography.Paragraph>计划：{mapping.schedule.cron??'—'} · 时区：{mapping.schedule.timezone??'—'}（计划不代表实际完成）</Typography.Paragraph>}
        <Typography.Paragraph>识别：{mapping.identity.parts.map(p=>p.property+' ← '+p.column).join('；')}</Typography.Paragraph>
        <Typography.Paragraph>字段：{mapping.fields.map(f=>f.property+(typeof f.column==='string'?' ← '+f.column:'（复杂映射）')).join('；')}</Typography.Paragraph>
        {mapping.invalid_reason&&<Alert type="warning" message="映射无效，需要重新核验。"/>}
        {!editable(mapping)&&<Alert type="warning" message="现有定义超出简单映射编辑范围；不会覆盖其复杂配置。"/>}
        {mapping.schedule.type==='cron'&&!cron&&<Alert type="warning" message="周期执行器当前不可用，不能编辑或启用周期配置；可尝试安全停用。"/>}
        {page!==1&&<Alert type="info" message="返回第一页核对最新运行后才可变更映射或提交运行。"/>}
        <Space wrap>
          <Button disabled={!canEdit||running||busy||!editable(mapping)} onClick={()=>setEdit(true)}>{mapping.schedule.type==='cron'?'编辑周期映射':'编辑手动映射'}</Button>
          <Button type="primary" disabled={!canMutate||running||busy||!mapping.enabled||mapping.state!=='ok'} onClick={()=>{setError(null);setConfirm({kind:'run',updatedAt:mapping.updated_at});}}>运行同步</Button>
          <Button disabled={!canMutate||running||busy||!mapping.enabled||mapping.state!=='ok'} onClick={()=>{setError(null);setConfirm({kind:'full',updatedAt:mapping.updated_at});}}>完整对账运行</Button>
          {mapping.schedule.type==='cron'&&<Button danger disabled={!canStop||busy} onClick={()=>{setError(null);setConfirm({kind:'disable',updatedAt:mapping.updated_at});}}>停用周期调度</Button>}
          <Button danger disabled={!canMutate||running||busy} onClick={()=>{setError(null);setConfirm({kind:'delete',updatedAt:mapping.updated_at});}}>删除映射</Button>
          <Button onClick={refresh}>刷新映射及运行状态</Button>
        </Space>
        {queued&&<Alert showIcon type="info" message="已接受运行请求，尚不代表实际同步完成。"
          description={<Space>运行编号：{queued.run_id}<Link to={'/tasks?job='+encodeURIComponent(queued.job_id)}>任务：{queued.job_id}</Link></Space>}/>}
        {error!==null&&!confirm&&<WriteError error={error}/>}
      </Space>
    </Card>}</Loading>
    {runs.error!==null&&<RequestError error={runs.error} retry={runs.retry}/>}
    <Card title="运行历史"><Table<Run> rowKey="id" loading={runs.busy} pagination={false} dataSource={runs.data?.items??[]} scroll={{x:'max-content'}} columns={[
      {title:'开始',render:(_,r)=>r.started_at?businessTime(r.started_at,me.timezone):'—'},
      {title:'完成',render:(_,r)=>r.finished_at?businessTime(r.finished_at,me.timezone):'—'},
      {title:'触发方式',render:(_,r)=>r.trigger==='schedule'?'周期':r.trigger==='manual'?'手动':r.trigger==='retry'?'重试':'未确认'},
      {title:'运行类型',render:(_,r)=>r.full_reconcile?'完整对账':'普通同步'},
      {title:'状态',render:(_,r)=><Tag>{r.status}</Tag>},
      {title:'源行数',dataIndex:'source_rows'}, {title:'发送',dataIndex:'sent'},
      {title:'创建 / 更新',render:(_,r)=>r.created+' / '+r.updated},
      {title:'源端跳过未变',dataIndex:'unchanged_skipped'},
      {title:'目标判定未变',dataIndex:'unchanged_by_target'},
      {title:'来源缺失',dataIndex:'missing_in_source'},
      {title:'已标记删除',dataIndex:'marked_deleted'},
      {title:'无效 / 重复 / 失败',render:(_,r)=>r.invalid_rows+' / '+r.duplicate_rows+' / '+r.failed},
      {title:'错误',render:(_,r)=>r.error_code||'—'},
      {title:'问题清单',render:(_,r)=>{const href=problemsPath(id,r);return href?<a href={href} download>下载 CSV（{r.problems_count}）</a>:'—';}}
    ]}/>
    <Pagination current={page} pageSize={30} showSizeChanger={false} total={runs.data?.total??0} onChange={setPage}/></Card>
    <Modal title={mapping?.schedule.type==="cron"?"编辑周期映射":"编辑手动映射"} open={edit} footer={null} width={760} destroyOnHidden onCancel={()=>setEdit(false)}>
      {edit&&mapping&&<MappingForm mapping={mapping} onClose={()=>setEdit(false)} onSaved={()=>{setEdit(false);refresh();}}/>}
    </Modal>
    <Modal title={confirm?.kind==='disable'?'确认停用周期调度':confirm?.kind==='delete'?'确认删除映射':confirm?.kind==='full'?'确认完整对账运行':'确认手动运行'} open={confirm!==null}
      okText={confirm?.kind==='disable'?'确认停用周期调度':confirm?.kind==='delete'?'确认删除映射':'确认提交运行'} cancelText="返回" confirmLoading={busy}
      okButtonProps={{disabled:(confirm?.kind==='disable'?!canStop:!canMutate||running)||busy||mapping?.updated_at!==confirm?.updatedAt,danger:confirm?.kind==='delete'||confirm?.kind==='disable'}}
      cancelButtonProps={{disabled:busy}} onCancel={()=>{if(!busy)setConfirm(null);}}
      onOk={()=>{void mutate();}}>
      <Typography.Paragraph>{confirm?.kind==='disable'?'保留当前映射定义，仅停用周期计划并由服务端取消尚未认领的任务。已有运行若无法安全停止，服务端会拒绝，不删除主程序记录。':confirm?.kind==='delete'?'仅删除本地同步定义及相关运行历史，不删除主程序记录。':'提交持久后台任务；实际写回会重新校验当前源权限、完整性、目标与执行器。不会自动删除主程序记录。'}</Typography.Paragraph>
      {confirm&&mapping?.updated_at!==confirm.updatedAt&&<Alert type="warning" message="映射已变化，请关闭确认后重新核对。"/>}
      {error!==null&&<WriteError error={error}/>}
    </Modal>
  </Space>;
}
