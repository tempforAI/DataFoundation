import { Alert, Button, Checkbox, Form, Input, InputNumber, Select, Space, Typography } from 'antd';
import { useCallback, useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useUnsaved } from '../../app/session';
import { RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { defaultInput,inputOf,object,parsedObject,sourceAllowed,validateSchema,validId,writeEndpoints } from './model';
import type { Action,ActionInput,Source } from './model';
export function DefinitionForm({action,onSaved,onClose}:{action?:Action;onSaved:(value:Action)=>void;onClose:()=>void}):ReactElement {
  const [draft,setDraft]=useState<ActionInput>(()=>action?inputOf(action):defaultInput());
  const [schema,setSchema]=useState(()=>JSON.stringify(draft.params_schema,null,2));const [ack,setAck]=useState(false);const [agentAck,setAgentAck]=useState(false);const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);const [validation,setValidation]=useState('');const [sourceQ,setSourceQ]=useState('');const [fieldKey,setFieldKey]=useState('');
  const sources=useRequest<components['schemas']['SourcesOut']>('/sources?limit=100&q='+encodeURIComponent(sourceQ));
  const sourceDetail=useRequest<Source|components['schemas']['SourcesOut']>(draft.source_id?'/sources/'+encodeURIComponent(draft.source_id):'/sources?limit=1');
  const choices=(sources.data?.items??[]).filter(sourceAllowed);const source=sourceDetail.data!==null&&'id' in sourceDetail.data&&sourceDetail.data.id===draft.source_id?sourceDetail.data:choices.find(s=>s.id===draft.source_id);
  const endpoints=writeEndpoints(source);const target=object(draft.target);
  let schemaDoc:Record<string,unknown>|null=null;try{schemaDoc=parsedObject(schema);}catch{/* JSON view remains available to repair */}
  const schemaProps=object(schemaDoc?.properties);const required=Array.isArray(schemaDoc?.required)?schemaDoc.required.filter((v):v is string=>typeof v==='string'):[];
  function changeField(key:string,change:Record<string,unknown>|null,requiredValue?:boolean):void{
    if(!schemaDoc)return;const properties=change===null?Object.fromEntries(Object.entries(schemaProps).filter(([name])=>name!==key)):{...schemaProps,[key]:change};
    const req=new Set(required);if(change===null||requiredValue===false)req.delete(key);else if(requiredValue===true)req.add(key);
    setSchema(JSON.stringify({...schemaDoc,properties,required:[...req]},null,2));
  }
  function addField():void{if(!/^[a-z][a-z0-9_]{0,63}$/.test(fieldKey)||Object.hasOwn(schemaProps,fieldKey)||Object.keys(schemaProps).length>=30)return;changeField(fieldKey,{type:'string',maxLength:100});setFieldKey('');}

  const update=(patch:Partial<ActionInput>):void=>setDraft(previous=>({...previous,...patch}));
  const unsaved=useCallback(()=>({editor:'form' as const}),[]);useUnsaved(unsaved);
  const selectSource=(id:string):void=>{const selected=choices.find(value=>value.id===id);update({source_id:id,target:selected?.type==='postgresql'?{kind:'sql',target_table:'',statement:'',where_mode:'key'}:{kind:'http',write_endpoint:''},max_affected_rows:selected?.type==='postgresql'?100:null});};
  async function save():Promise<void>{if(busy)return;setError(null);setValidation('');
    try {if(!validId(draft.source_id)||!draft.key.match(/^[a-z][a-z0-9_]{0,63}$/)||!draft.name.trim()||draft.description.length<10||!draft.confirm_template.trim())throw new Error('请完整填写合法的定义。');
      if(!draft.irreversible&&!ack&&action?.irreversible!==false)throw new Error('请确认目标系统允许自行撤销。');if(draft.agent_enabled&&!agentAck&&action?.agent_enabled!==true)throw new Error('请确认智能体可用。');
      const params=parsedObject(schema);validateSchema(params,draft.max_affected_rows??1000);
      if(!source||!sourceAllowed(source))throw new Error('数据源当前不可写回，请刷新或先允许写回。');
      if(target.kind==='http'&&(typeof target.write_endpoint!=='string'||!endpoints.some(ep=>ep.value===target.write_endpoint)&&target.write_endpoint!==action?.target.write_endpoint))throw new Error('请选择真实写端点。');
      if(target.kind==='sql'&&(typeof target.statement!=='string'||!target.statement.trim()||typeof target.target_table!=='string'||!/^\w+\.\w+$/.test(target.target_table)||!Number.isInteger(draft.max_affected_rows)||Number(draft.max_affected_rows)<1||Number(draft.max_affected_rows)>1000))throw new Error('请填写 PostgreSQL 写语句、真实 schema.table 和行数上限。');
      const body:ActionInput={...draft,params_schema:params};setBusy(true);
      const saved=action?await request<Action>('PUT','/actions/'+encodeURIComponent(action.id),{body:{...body,enabled:false,expected_version:action.version} satisfies components['schemas']['Update']}):await request<Action>('POST','/actions',{body});
      onSaved(saved);
    }catch(err){setError(err);setValidation(err instanceof Error?err.message:'定义保存失败。');}finally{setBusy(false);}}
  return <Form layout="vertical"><Space direction="vertical" style={{width:'100%'}}>
    <Alert type="info" message={action?'修改定义时停用动作；需要用新版本试演证明后再启用。':'新建动作默认为停用，必须试演证明后启用。'}/>
    {error!==null&&<RequestError error={error}/>} {validation&&<Alert type="warning" message={validation}/>}
    <Form.Item label="Key"><Input disabled={Boolean(action)} value={draft.key} maxLength={64} onChange={e=>update({key:e.target.value})}/></Form.Item>
    <Form.Item label="名称"><Input value={draft.name} maxLength={50} onChange={e=>update({name:e.target.value})}/></Form.Item>
    <Form.Item label="说明（10–500字）"><Input.TextArea value={draft.description} maxLength={500} onChange={e=>update({description:e.target.value})}/></Form.Item>
    <Form.Item label="允许写回且已启用的数据源"><Select aria-label="数据源" showSearch filterOption={false} onSearch={setSourceQ} disabled={Boolean(action)} value={draft.source_id||null} onChange={selectSource} options={choices.map(s=>({label:s.name,value:s.id}))}/></Form.Item>
    {sources.error!==null&&<RequestError error={sources.error} retry={sources.retry}/>}
    {choices.length===0&&!sources.busy&&sources.error===null&&<Alert type="warning" message="没有已启用且允许写回的可发现数据源，请先配置数据源。"/>}
    {target.kind==='sql'?<><Form.Item label="实际目标表 schema.table"><Input value={String(target.target_table??'')} onChange={e=>update({target:{...target,target_table:e.target.value}})}/></Form.Item><Form.Item label="PostgreSQL 参数化写语句"><Input.TextArea rows={5} value={String(target.statement??'')} onChange={e=>update({target:{...target,statement:e.target.value}})}/></Form.Item><Form.Item label="条件模式"><Select value={String(target.where_mode??'key')} options={[{value:'key',label:'主键'},{value:'bounded',label:'有界条件'}]} onChange={value=>update({target:{...target,where_mode:value}})}/></Form.Item><Form.Item label="单次最大影响行数"><InputNumber<number> min={1} max={1000} value={draft.max_affected_rows??null} onChange={value=>update({max_affected_rows:value})}/></Form.Item></>:<Form.Item label="真实 HTTP 写端点"><Select aria-label="写端点" value={String(target.write_endpoint??'')||null} options={endpoints} onChange={value=>update({target:{kind:'http',write_endpoint:value}})}/></Form.Item>}
    {schemaDoc&&<Space direction="vertical" style={{width:'100%'}}><Typography.Text strong>参数字段</Typography.Text><Space><Input aria-label="新增参数 key" value={fieldKey} maxLength={64} onChange={e=>setFieldKey(e.target.value)}/><Button onClick={addField}>添加参数</Button></Space>
    {Object.entries(schemaProps).map(([key,value])=>{const spec=object(value);return <Space key={key} wrap><Typography.Text code>{key}</Typography.Text><Select aria-label={key+' 类型'} value={String(spec.type??'string')} options={['string','integer','number','boolean','array'].map(type=>({value:type,label:type}))} onChange={type=>changeField(key,{type,...(type==='string'?{maxLength:100}:type==='array'?{maxItems:10,items:{type:'string',maxLength:100}}:{}),...(spec['x-df-sensitive']===true?{'x-df-sensitive':true}:{})})}/>{spec.type==='string'&&<InputNumber<number> aria-label={key+' 最大长度'} min={0} max={1000} value={typeof spec.maxLength==='number'?spec.maxLength:null} onChange={value=>changeField(key,{...spec,maxLength:value})}/>}<Checkbox checked={required.includes(key)} onChange={e=>changeField(key,spec,e.target.checked)}>必填</Checkbox><Checkbox checked={spec['x-df-sensitive']===true} onChange={e=>changeField(key,{...spec,'x-df-sensitive':e.target.checked})}>敏感</Checkbox><Button danger type="link" onClick={()=>changeField(key,null)}>删除参数</Button></Space>;})}</Space>}
    <Form.Item label="参数定义 JSON（封闭 Schema）"><Input.TextArea aria-label="参数定义" rows={8} value={schema} onChange={e=>setSchema(e.target.value)}/></Form.Item>
    <Typography.Text type="secondary">仅允许字符串、整数、数字、布尔和有限数组；字符串必须定义 maxLength。敏感参数设 x-df-sensitive: true。服务端仍会校验全部规则。</Typography.Text>
    <Form.Item label="确认文案模板"><Input.TextArea rows={2} maxLength={300} value={draft.confirm_template} onChange={e=>update({confirm_template:e.target.value})}/></Form.Item>
    <Typography.Text type="secondary">支持 {'{{params.x}}'}、{'{{affected_rows}}'}。真实确认以服务端预演摘要为准。</Typography.Text>
    <Form.Item label="幂等键模板（非敏感参数）"><Input maxLength={200} value={draft.idempotency_key_template} onChange={e=>update({idempotency_key_template:e.target.value})}/></Form.Item>
    <Form.Item label="超时（秒）"><InputNumber<number> min={1} max={30} value={draft.timeout_seconds} onChange={value=>update({timeout_seconds:value??10})}/></Form.Item>
    <Checkbox checked={draft.irreversible} onChange={e=>{update({irreversible:e.target.checked});setAck(false);}}>执行后不可撤回</Checkbox>
    {!draft.irreversible&&action?.irreversible!==false&&<Checkbox checked={ack} onChange={e=>setAck(e.target.checked)}>我确认目标系统里可以自行撤销该操作</Checkbox>}
    <Checkbox checked={draft.agent_enabled} onChange={e=>{update({agent_enabled:e.target.checked});setAgentAck(false);}}>智能体可用</Checkbox>
    {draft.agent_enabled&&action?.agent_enabled!==true&&<Checkbox checked={agentAck} onChange={e=>setAgentAck(e.target.checked)}>确认启用后会出现在主程序智能体提议工具清单</Checkbox>}
    <Space><Button type="primary" loading={busy} onClick={()=>{void save();}}>保存停用定义</Button><Button disabled={busy} onClick={onClose}>取消</Button></Space>
  </Space></Form>;
}
