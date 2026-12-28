import { Alert, Button, Card, Input, Modal, Pagination, Select, Space, Table, Tag, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate } from 'react-router';
import { request } from '../../api/client';
import { useSession } from '../../app/session';
import type { components } from '../../api/schema';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import type { Source } from './types';

type ObjectRow=components['schemas']['SourceObject'];
type ObjectList=components['schemas']['SourceObjects'];
type ObjectColumn=components['schemas']['ObjectColumn'];
type ObjectKind='table'|'view'|'endpoint'|'sheet'|'csv';
const KIND_OPTIONS:{value:ObjectKind|'';label:string}[]=[{value:'',label:'全部类型'},{value:'table',label:'表'},{value:'view',label:'视图'},
  {value:'endpoint',label:'接口'},{value:'sheet',label:'工作表'},{value:'csv',label:'CSV'}];
function primaryKeyText(row:ObjectRow):string{return row.primary_key?.length?row.primary_key.join('、'):'未提供';}
type Sample=components['schemas']['SampleOut'];
export function SourceObjects({source,manages}:{source:Source;manages:boolean}):ReactElement{
  const {me}=useSession();const navigate=useNavigate();
  const [q,setQ]=useState('');
  const [search,setSearch]=useState('');
  const [page,setPage]=useState(1);
  const [kind,setKind]=useState<ObjectKind|''>('');
  const [selected,setSelected]=useState<ObjectRow|null>(null);
  const [details,setDetails]=useState<ObjectRow|null>(null);
  const [registration,setRegistration]=useState<{row:ObjectRow;version:number;label:string;description:string;hidden:string[]}|null>(null);
  const [registering,setRegistering]=useState(false);
  const [registerError,setRegisterError]=useState<unknown>(null);
  const canRegister=manages&&me.features.includes('df.dataset.manage')&&source.lifecycle==='enabled'&&source.connectivity.status==='ok'&&!source.connectivity.needs_retest;
  async function register():Promise<void>{
    if(!registration||!canRegister||registering)return;
    setRegistering(true);setRegisterError(null);
    try{
      const created=await request<components['schemas']['RegisteredDataset']>('POST','/datasets',{body:{
        source_id:source.id,method:'table',source_config_version:registration.version,object_id:registration.row.id,
        label:registration.label,description:registration.description,hidden_columns:registration.hidden,
      }});
      setRegistration(null);void navigate('/datasets/'+encodeURIComponent(created.id));
    }catch(err){setRegisterError(err);}finally{setRegistering(false);}
  }
  const base='/sources/'+encodeURIComponent(source.id)+'/objects';
  const query=new URLSearchParams({q:search,include:'columns',limit:'20',offset:String((page-1)*20)});
  if(kind)query.set('kind',kind);
  const result=useRequest<ObjectList>(base+'?'+query);
  const sample=useRequest<Sample>(selected&&manages?base+'/'+encodeURIComponent(selected.id)+'/sample?limit=20':null);
  return <Card title="已发现的对象" extra={<Button onClick={result.retry}>刷新</Button>}>
    <Space direction="vertical" style={{width:'100%'}}>
      <Typography.Text type="secondary">仅显示当前完成发现版本、当前授权可见的元数据。结构样本不代表整表，也不证明该对象已接入 SQL 网关。</Typography.Text>
      <Input.Search aria-label="搜索对象" placeholder="表或视图" value={q} maxLength={100} onChange={e=>setQ(e.target.value)} onSearch={value=>{setSearch(value);setPage(1);}}/>
      <Select<ObjectKind|''> aria-label="对象类型筛选" value={kind} options={KIND_OPTIONS} virtual={false} style={{width:160}}
        onChange={value=>{setKind(value);setPage(1);}}/>
      {result.error!==null?<RequestError error={result.error} retry={result.retry}/>:<Loading busy={result.busy}>
        {result.data&&<>
          <Table<ObjectRow> rowKey="id" size="small" dataSource={result.data.items} pagination={false} columns={[
            {title:'Schema',dataIndex:'schema_name'},
            {title:'对象',dataIndex:'object_name'},
            {title:'类型',dataIndex:'object_kind',render:value=><Tag>{String(value)}</Tag>},
            {title:'预估行数',render:(_,row)=>row.row_estimate??'—'},
            {title:'预估体积（字节）',render:(_,row)=>row.bytes_estimate??'未提供'},
            {title:'主键',render:(_,row)=>primaryKeyText(row)},
            {title:'操作',render:(_,row)=><Space wrap>
              <Button size="small" onClick={()=>setDetails(row)}>字段</Button>
              {manages&&row.object_kind==='table'&&<Button size="small" onClick={()=>setSelected(row)}>查看样本</Button>}
              {canRegister&&row.object_kind==='table'&&!row.registered_dataset_id&&<Button size="small" onClick={()=>{setRegisterError(null);setRegistration({row,version:source.config_version,label:'',description:'',hidden:[]});}}>登记数据集</Button>}
              {row.registered_dataset_id&&<Link to={'/datasets/'+encodeURIComponent(row.registered_dataset_id)}>数据集</Link>}
            </Space>}
          ]}/>
          <Pagination current={page} total={result.data.total} pageSize={20} showSizeChanger={false} showTotal={total=>`共 ${total} 个对象`} onChange={setPage}/>
        </>}
      </Loading>}
    </Space>
    <Modal open={registration!==null} title="登记表为数据集" confirmLoading={registering} onCancel={()=>{if(!registering)setRegistration(null);}} onOk={()=>{void register();}} okText="登记" cancelText="返回">
      {registration&&<Space direction="vertical" style={{width:'100%'}}>
        <Alert type="info" message="登记元数据，不执行写入或复制客户表。当前登记不代表已接入 SQL 网关；字段敏感级等待人工核对。"/>
        <Typography.Text>{registration.row.schema_name}.{registration.row.object_name}</Typography.Text>
        <label>显示名称（可选）<Input value={registration.label} maxLength={50} onChange={e=>setRegistration({...registration,label:e.target.value})}/></label>
        <label>说明（可选）<Input.TextArea value={registration.description} maxLength={1000} onChange={e=>setRegistration({...registration,description:e.target.value})}/></label>
        <Typography.Text>发现的主键：{registration.row.primary_key.length?registration.row.primary_key.join('、'):'未发现主键'}</Typography.Text>
        {Boolean(registration.row.columns?.length)&&<label>明确不登记的字段（可选）
          <Select<string[]> mode="multiple" value={registration.hidden} options={(registration.row.columns??[]).map(c=>({value:c.name,label:c.name}))}
            aria-label="明确不登记的字段" style={{width:'100%'}} onChange={values=>setRegistration({...registration,hidden:values})}/>
          <Typography.Text type="secondary">排除后不会因后续发现而自动恢复。系统、未知或不允许的字段也由服务端独立排除。</Typography.Text>
        </label>}

      </Space>}
      {registerError!==null&&<RequestError error={registerError}/>}
    </Modal>
    <Modal open={details!==null} title={details?.schema_name+'.'+details?.object_name} width={760} footer={null} onCancel={()=>setDetails(null)}>
      {details&&<Table<ObjectColumn> size="small" rowKey="ordinal" dataSource={details.columns??[]} pagination={{pageSize:20}} columns={[
        {title:'字段',dataIndex:'name'},{title:'原始类型',dataIndex:'native_type'},
        {title:'逻辑类型',render:(_,column)=><Space>{column.logical_type}{column.logical_type==='unknown'&&<Tag>类型未识别</Tag>}</Space>},
        {title:'可空',render:(_,column)=>column.nullable===true?'是':column.nullable===false?'否':'未提供'},
        {title:'推断类型',render:(_,column)=>column.inferred===true?'是':column.inferred===false?'否':'未提供'},
        {title:'说明',dataIndex:'comment'},
      ]}/>}
    </Modal>
    <Modal open={selected!==null} title="受限数据样本" width={900} footer={null} onCancel={()=>setSelected(null)}>
      <Typography.Paragraph type="secondary">最多 20 行，列和值由服务端重新校验权限、截断或屏蔽。样本仅在当前页面显示。</Typography.Paragraph>
      {sample.error!==null?<RequestError error={sample.error} retry={sample.retry}/>:<Loading busy={sample.busy}>{selected&&sample.data&&<>
        {sample.data.truncated&&<Tag color="orange">样本已截断</Tag>}
        <Table size="small" pagination={false} scroll={{x:'max-content'}} rowKey="key" dataSource={sample.data.rows.map((cells,key)=>({key,cells}))}
          columns={sample.data.columns.map((column,index)=>({title:column.name,key:String(index),render:(_:unknown,row:{key:number;cells:(string|null)[]})=>row.cells[index]??'NULL'}))}/>
      </>}</Loading>}
    </Modal>
  </Card>;
}
