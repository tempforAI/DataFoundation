import { Alert, Button, Descriptions, Input, Modal, Space, Table, Tag, Typography } from 'antd';
import { useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate, useParams } from 'react-router';
import { request } from '../../api/client';
import type { components, paths } from '../../api/schema';
import { useSession } from '../../app/session';
import { SensitivityTag } from '../../shared/format';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { DatasetRefresh } from './DatasetRefresh';
import { DatasetRetire } from './DatasetRetire';
import { DatasetLineage } from './DatasetLineage';
import { DatasetOriginFacts } from './DatasetOriginFacts';
import { validId } from '../tasks/workModel';

type DatasetOut=paths['/api/v1/datasets/{id}']['get']['responses'][200]['content']['application/json'];
type Column=components['schemas']['CatalogColumn'];
type Stamp={if_updated_at:string;policy_version:number;source_config_version:number|null};
type Approval={column:Column;basis:DatasetOut};
type Edit={basis:DatasetOut;label:string;description:string;row_meaning:string};
const SEMANTIC_LABELS:Record<string,string>={money:'金额',quantity:'数量',percent:'百分比',duration:'时长',time:'时间',level:'等级',category:'类别',person:'人员',org:'组织',place:'地点',code:'编码',name:'名称',phone:'手机号',email:'邮箱',id_card:'身份证号',bank:'银行卡号',text:'文本',file:'文件'};
const MASK_LABELS:Record<string,string>={mask_phone:'手机号脱敏',mask_email:'邮箱脱敏',mask_id:'身份证号脱敏',mask_bank:'银行卡号脱敏',mask_name:'姓名脱敏',mask_address:'地址脱敏',mask_money_band:'金额区间',mask_year:'仅保留年份',mask_text:'文本脱敏',mask_null:'置空脱敏'};
function registeredStamp(ds:DatasetOut):Stamp|null{
  if(typeof ds.policy_version!=='number'||ds.upstream_deleted||ds.schema_drift)return null;
  if(ds.kind==='federated'&&ds.origin==='table'&&typeof ds.source_config_version==='number')
    return {if_updated_at:ds.updated_at,policy_version:ds.policy_version,source_config_version:ds.source_config_version};
  if(ds.kind==='lake'&&ds.storage==='file_snapshot'&&ds.origin==='upload')
    return {if_updated_at:ds.updated_at,policy_version:ds.policy_version,source_config_version:null};
  return null;
}
export function Dataset():ReactElement{
  const {id=''}=useParams();const {me}=useSession();
  return <DatasetDetail key={JSON.stringify([me.tenant?.id??null,me.user?.id??null,id,me.features.includes('df.catalog.view'),me.features.includes('df.dataset.manage')])}/>;
}
function DatasetDetail():ReactElement{
  const {id=''}=useParams();const {me}=useSession();const navigate=useNavigate();
  const alive=useRef(true);const catalogPending=useRef(false);
  useLayoutEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  const result=useRequest<DatasetOut>('/datasets/'+encodeURIComponent(id));
  const [approval,setApproval]=useState<Approval|null>(null);
  const [edit,setEdit]=useState<Edit|null>(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState<unknown>(null);
  const [catalogJob,setCatalogJob]=useState<string|null>(null);
  const [catalogReceiptUnknown,setCatalogReceiptUnknown]=useState(false);
  const hasCatalogSubject=Boolean(me.tenant?.id&&me.user?.id);
  const ds=result.data;
  const factsOfCurrent=ds&&!result.busy&&result.error===null&&typeof ds.id==='string'&&id.length===36&&validId(id)&&ds.id.toLowerCase()===id.toLowerCase()?ds:null;
  const ownerOfCurrent=ds&&typeof ds.id==='string'&&validId(id)&&ds.id.toLowerCase()===id.toLowerCase()?ds.owner:null;
  const returnedNames=new Set(ds?.columns.filter(c=>!c.is_system&&!c.removed).map(c=>c.name)??[]);
  const primaryKey=ds?.primary_key.filter(name=>returnedNames.has(name))??[];
  const requiredFilters=ds?.required_filters.filter(name=>returnedNames.has(name))??[];
  const manages=Boolean(ds&&ds.my_actions.includes('manage')&&me.features.includes('df.dataset.manage'));
  const canEdit=Boolean(ds&&manages&&registeredStamp(ds));
  const canApprove=Boolean(ds&&manages&&(registeredStamp(ds)||(ds.kind==='api'&&typeof ds.source_config_version==='number')));
  async function approve():Promise<void>{
    if(!approval||!manages||approval.basis.id!==id||busy)return;
    const {basis,column}=approval;
    const stamp=basis.kind==='api'&&typeof basis.source_config_version==='number'
      ?{source_config_version:basis.source_config_version}:registeredStamp(basis);
    if(!stamp)return;
    setBusy(true);setError(null);
    try{await request('PATCH','/datasets/'+encodeURIComponent(id)+'/columns',{body:{...stamp,columns:[{name:column.name,confirm_sensitivity:true}]}});setApproval(null);result.retry();}
    catch(err){setError(err);}finally{setBusy(false);}
  }
  async function save():Promise<void>{
    if(!edit||!manages||edit.basis.id!==id||busy)return;
    const stamp=registeredStamp(edit.basis);if(!stamp)return;
    setBusy(true);setError(null);
    try{
      await request<DatasetOut>('PATCH','/datasets/'+encodeURIComponent(id),{body:{...stamp,label:edit.label,description:edit.description,row_meaning:edit.row_meaning}});
      setEdit(null);result.retry();
    }catch(err){setError(err);}finally{setBusy(false);}
  }
  async function catalog():Promise<void>{
    if(!hasCatalogSubject||!ds||!validId(id)||ds.id.toLowerCase()!==id.toLowerCase()||!manages||busy||catalogPending.current)return;
    catalogPending.current=true;setBusy(true);setError(null);setCatalogJob(null);setCatalogReceiptUnknown(false);
    try{
      const out=await request<{job_id?:unknown}|null>('POST','/catalog/datasets/'+encodeURIComponent(ds.full_name)+'/ai-describe');
      if(!alive.current)return;
      if(typeof out?.job_id!=='string'||!validId(out.job_id)){setCatalogReceiptUnknown(true);return;}
      setCatalogJob(out.job_id);
    }catch(err){if(alive.current)setError(err);}
    finally{catalogPending.current=false;if(alive.current)setBusy(false);}
  }
  return <Space direction="vertical" style={{width:'100%'}}>
    <Link to="/catalog">数据目录</Link>
    <Typography.Title level={2}>{ds?.full_name??'数据集详情'}</Typography.Title>
    {result.error!==null&&<RequestError error={result.error} retry={result.retry}/>}
    {error!==null&&!approval&&!edit&&<RequestError error={error}/>}
    <Loading busy={result.busy}>{ds&&<>
      <Descriptions column={1} bordered items={[
        {key:'name',label:'名称',children:ds.label||ds.name},
        {key:'desc',label:'说明',children:ds.description||'—'},
        {key:'meaning',label:'每行含义',children:ds.row_meaning||'—'},
        {key:'owner',label:'负责人',children:ownerOfCurrent?<Space direction="vertical" size="small"><Typography.Text>{typeof ownerOfCurrent.name==='string'&&ownerOfCurrent.name.trim()?ownerOfCurrent.name:'未返回负责人姓名'}</Typography.Text>{typeof ownerOfCurrent.id==='string'&&validId(ownerOfCurrent.id)&&<Link to={'/catalog?owner_id='+encodeURIComponent(ownerOfCurrent.id)}>查看此人负责的数据集</Link>}</Space>:'未返回负责人'},
        {key:'scope',label:'当前权限',children:ds.my_actions.map(a=><Tag key={a}>{a}</Tag>)},
        {key:'kind',label:'类型',children:ds.api_only?'仅接口读取':ds.kind},
        {key:'primary-key',label:'主键（当前返回）',children:<Space direction="vertical">{primaryKey.length>0?<Space wrap>{primaryKey.map(name=><Tag key={name}>{name}</Tag>)}</Space>:<Typography.Text>未返回可见主键</Typography.Text>}<Typography.Text type="secondary">仅展示本次返回的可见字段，不代表完整主键。</Typography.Text></Space>},
        {key:'required-filters',label:'必带过滤列（当前返回）',children:<Space direction="vertical">{requiredFilters.length>0?<Space wrap>{requiredFilters.map(name=><Tag key={name}>{name}</Tag>)}</Space>:<Typography.Text>未返回可见必带过滤列</Typography.Text>}<Typography.Text type="secondary">查询要求以服务端校验为准。</Typography.Text></Space>},
        {key:'rows',label:'预估行数',children:ds.row_estimate??'—'},
      ]}/>
      {factsOfCurrent&&<DatasetOriginFacts dataset={factsOfCurrent} timezone={me.timezone}/>}
      {ds.large_table&&<Alert type="warning" showIcon message="大表数据集" description="查询时请注意数据范围，并遵守服务端要求的必带过滤条件。"/>}
      {ds.schema_drift&&<Alert type="warning" message="检测到结构变更，部分数据可能需要刷新或重新确认。"/>}
      {catalogReceiptUnknown&&<Alert type="warning" showIcon message="编目回执缺少有效任务编号，请在任务中心核对，请勿重复提交。"/>}
      {catalogJob&&<Alert type="success" message="编目任务已提交" description={<Space direction="vertical"><Typography.Text>{'任务编号：'+catalogJob}</Typography.Text><Link to={'/tasks?job='+encodeURIComponent(catalogJob)}>在任务中心查看进度</Link></Space>}/>}
      {manages&&<Space wrap>{canEdit&&<Button onClick={()=>{setError(null);setEdit({basis:ds,label:ds.label,description:ds.description,row_meaning:ds.row_meaning});}}>编辑说明</Button>}<Button loading={busy} disabled={!hasCatalogSubject} onClick={()=>{void catalog();}}>生成编目建议</Button><Link to={'/catalog/suggestions?dataset_id='+encodeURIComponent(ds.id)}>查看建议</Link></Space>}
      <DatasetRefresh key={ds.id} dataset={ds} manages={manages} onChanged={result.retry}/>
      <DatasetRetire key={'retire-'+ds.id} dataset={ds} feature={me.features.includes('df.dataset.manage')} disabled={busy||approval!==null||edit!==null} onRefresh={result.retry} onRetired={()=>{void navigate('/catalog',{replace:true});}}/>
      {me.features.includes('df.catalog.view')&&<DatasetLineage key={'lineage-'+ds.id} dataset={ds.id} sourceLink={me.features.includes('df.source.manage')}/>}
      <Typography.Title level={4}>字段（当前返回 {ds.columns.length} 列）</Typography.Title>
      <Table<Column> size="small" rowKey="id" dataSource={ds.columns} pagination={{pageSize:20}} scroll={{x:'max-content'}}
        columns={[
          {title:'字段',dataIndex:'name',key:'name'},
          {title:'中文名',key:'label',render:(_,c)=>c.label||'—'},
          {title:'说明',dataIndex:'description',key:'description'},
          {title:'逻辑类型',key:'type',render:(_,c)=><Space>{c.logical_type}{c.logical_type==='unknown'&&<Tag color="orange">类型未识别</Tag>}</Space>},
          {title:'业务类型',key:'semantic',render:(_,c)=>c.semantic_type===null?'—':Object.hasOwn(SEMANTIC_LABELS,c.semantic_type)?SEMANTIC_LABELS[c.semantic_type]:'其他业务类型'},
          {title:'敏感级',key:'sensitivity',render:(_,c)=><Space><SensitivityTag value={c.sensitivity}/>{c.my_rule==='mask'&&<Tag>脱敏</Tag>}{c.sensitivity_pending&&<Tag color="orange">待确认</Tag>}</Space>},
          {title:'当前脱敏方式',key:'mask',render:(_,c)=>c.my_rule==='mask'?(c.mask_fn!==null&&Object.hasOwn(MASK_LABELS,c.mask_fn)?MASK_LABELS[c.mask_fn]:'已脱敏'):'—'},
          ...(canApprove?[{title:'操作',key:'action',render:(_:unknown,c:Column)=>c.sensitivity_pending?<Button size="small" onClick={()=>{setError(null);setApproval({column:c,basis:ds});}}>确认当前敏感级</Button>:null}]:[]),
        ]}/>
    </>}</Loading>
    <Modal title="确认字段敏感级" open={approval!==null} onCancel={()=>{if(!busy)setApproval(null);}} onOk={()=>{void approve();}} okText="确认" cancelText="返回" confirmLoading={busy}>
      <Typography.Paragraph>确认当前字段分类，不降低敏感级。服务端会核对此时的数据源版本及授权。</Typography.Paragraph>
      {approval&&<Typography.Text>{approval.column.name} <SensitivityTag value={approval.column.sensitivity}/></Typography.Text>}
      {error!==null&&<RequestError error={error}/>}
    </Modal>
    <Modal title="编辑数据集说明" open={edit!==null} onCancel={()=>{if(!busy)setEdit(null);}} onOk={()=>{void save();}} okText="保存" cancelText="返回" confirmLoading={busy}>
      {edit&&<Space direction="vertical" style={{width:'100%'}}>
        <label>显示名称<Input value={edit.label} maxLength={50} onChange={e=>setEdit({...edit,label:e.target.value})}/></label>
        <label>说明<Input.TextArea value={edit.description} maxLength={1000} onChange={e=>setEdit({...edit,description:e.target.value})}/></label>
        <label>每行含义<Input value={edit.row_meaning} maxLength={60} onChange={e=>setEdit({...edit,row_meaning:e.target.value})}/></label>
        <Typography.Text type="secondary">仅修改说明，不改变物理数据、主键或授权。若数据集已更新，请重新打开编辑页。</Typography.Text>
      </Space>}
      {error!==null&&<RequestError error={error}/>}
    </Modal>
  </Space>;
}
