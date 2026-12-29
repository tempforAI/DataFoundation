import { Alert, Button, Form, Input, List, Modal, Space, Typography } from 'antd';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, request } from '../../api/client';
import type { components } from '../../api/schema';
import { useUnsaved } from '../../app/session';
import { RequestError } from '../../shared/RequestState';
import type { Source } from './types';

type Patch = components['schemas']['SourcePatch'];
type Impact = components['schemas']['ImpactOut'];
type Operation = 'disable' | 'delete';

function record(value:unknown):value is Record<string,unknown>{
  return value!==null&&typeof value==='object'&&!Array.isArray(value);
}
function fields(value:Record<string,unknown>,names:readonly string[]):boolean{
  const keys=Object.keys(value);return keys.length===names.length&&keys.every(key=>names.includes(key));
}
function directItem(value:unknown):value is Impact['items'][number]{
  if(!record(value)||!fields(value,['kind','id','name','effect','depth'])||value.effect!=='blocked'||value.depth!==1)return false;
  if(typeof value.kind!=='string'||!['dataset','action','file_version','discovery','job'].includes(value.kind))return false;
  if(value.id===null&&value.name===null)return true;
  return (value.kind==='dataset'||value.kind==='action')&&typeof value.id==='string'&&value.id.length===36&&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value.id)&&
    typeof value.name==='string'&&value.name.trim().length>0;
}
function directImpact(value:unknown):Impact|null{
  if(!record(value)||!fields(value,['impact_digest','items','total','truncated','blocked'])||
    typeof value.impact_digest!=='string'||value.impact_digest.length!==16||!(/^[0-9a-f]{16}$/).test(value.impact_digest)||
    !Array.isArray(value.items)||value.items.length>5000||(typeof value.total!=='number'||!Number.isSafeInteger(value.total))||
    value.total!==value.items.length||value.truncated!==false||typeof value.blocked!=='boolean'||
    value.blocked!==(value.items.length>0))return null;
  const items:unknown[]=value.items;
  if(!items.every(directItem))return null;
  return {impact_digest:value.impact_digest,items,total:items.length,truncated:false,blocked:value.blocked};
}

export function SourceMutations({source,onChanged,onDeleted}:{source:Source;onChanged:()=>void;onDeleted:()=>void}):ReactElement{
  const [editing,setEditing]=useState(false);
  const [snapshot,setSnapshot]=useState<Source|null>(null);
  const [name,setName]=useState('');
  const [description,setDescription]=useState('');
  const [config,setConfig]=useState('');
  const [slot,setSlot]=useState('');
  const [credential,setCredential]=useState('');
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState<unknown>(null);
  const [validation,setValidation]=useState('');
  const [operation,setOperation]=useState<Operation|null>(null);
  const [impact,setImpact]=useState<Impact|null>(null);
  const [confirmation,setConfirmation]=useState('');
  const [impactChanged,setImpactChanged]=useState(false);
  const [impactReview,setImpactReview]=useState<'original'|'required'|'confirmed'>('original');
  const [impactSource,setImpactSource]=useState<string|null>(null);
  const disableGeneration=useRef(0);
  const currentSource=useRef({id:source.id,lifecycle:source.lifecycle});
  useLayoutEffect(()=>{
    currentSource.current={id:source.id,lifecycle:source.lifecycle};
  },[source.id,source.lifecycle]);
  useLayoutEffect(()=>()=>{disableGeneration.current+=1;},[source.id]);
  const canDisable=source.lifecycle==='draft'||source.lifecycle==='enabled';
  const currentImpact=operation!=='disable'||impactSource===source.id&&(impactReview==='original'||canDisable);
  const visibleImpact=currentImpact?impact:null;
  const dirty=editing&&Boolean(snapshot&&(name!==snapshot.name||description!==snapshot.description||config||slot||credential));
  const draft=useCallback(()=>dirty?{editor:'form' as const}:null,[dirty]);
  useUnsaved(draft);
  const path='/sources/'+encodeURIComponent(source.id);
  function startEdit():void{
    setSnapshot(source);setName(source.name);setDescription(source.description);setConfig('');setSlot(source.type==='postgresql'?'password':'');setCredential('');setError(null);setValidation('');setEditing(true);
  }
  function closeEdit():void{if(busy)return;setEditing(false);setCredential('');setConfig('');setSnapshot(null);}
  async function save():Promise<void>{
    if(busy||!snapshot)return;setValidation('');setError(null);
    const patch:Patch={config_version:snapshot.config_version,if_updated_at:snapshot.updated_at};
    if(name!==snapshot.name)patch.name=name;
    if(description!==snapshot.description)patch.description=description;
    if(config.trim()) {
      try{const parsed:unknown=JSON.parse(config);if(!parsed||typeof parsed!=='object'||Array.isArray(parsed))throw new Error();patch.config=parsed as Record<string,unknown>;}
      catch{setValidation('请填写完整的合法 JSON 配置对象，不要包含凭证。');return;}
    }
    if(credential){if(!slot.trim()){setValidation('请填写凭证槽名称。');return;}patch.credentials={[slot]:credential};}
    if(Object.keys(patch).length===2){setValidation('没有需要保存的修改。');return;}
    setBusy(true);
    try{await request<Source>('PATCH',path,{body:patch});setEditing(false);setCredential('');setConfig('');setSnapshot(null);onChanged();}
    catch(err){setError(err);}finally{setBusy(false);}
  }
  async function inspect(op:Operation):Promise<void>{
    const afterConflict=op==='disable'&&impactSource===source.id&&impactReview!=='original';
    if(busy||(afterConflict&&!canDisable))return;
    const run=op==='disable'?++disableGeneration.current:null;
    if(op==='disable'){setImpactSource(source.id);setImpactChanged(false);setImpactReview(afterConflict?'required':'original');}
    setOperation(op);setImpact(null);setError(null);setConfirmation('');setBusy(true);
    const current=()=>run===null||(run===disableGeneration.current&&currentSource.current.id===source.id);
    try{
      const next=await request<Impact>('GET',path+'/impact');
      if(!current())return;
      if(afterConflict){
        const checked=currentSource.current.lifecycle==='draft'||currentSource.current.lifecycle==='enabled'?directImpact(next):null;setImpact(checked);
        if(checked&&!checked.blocked&&checked.items.length===0)setImpactReview('confirmed');
      }else setImpact(next);
    }catch(err){if(current())setError(err);}finally{if(current())setBusy(false);}
  }
  async function execute():Promise<void>{
    if(!operation||!impact||impact.blocked||busy||(operation==='delete'&&confirmation!==source.name)||
      (operation==='disable'&&(!currentImpact||impactReview==='required')))return;
    const run=operation==='disable'?++disableGeneration.current:null;
    let waitingForDisableResponse=operation==='disable';
    const current=()=>run===null||(run===disableGeneration.current&&currentSource.current.id===source.id);
    setBusy(true);setError(null);
    try{
      if(operation==='disable'){
        await request('POST',path+'/disable',{body:{impact_digest:impact.impact_digest}});
        waitingForDisableResponse=false;
        if(!current())return;
        setImpactReview('original');setImpactChanged(false);setOperation(null);onChanged();
      }else{await request('DELETE',path,{body:{impact_digest:impact.impact_digest,cascade_datasets:true,delete_data:false}});setOperation(null);onDeleted();}
    }catch(err){
      if(!current())return;
      setError(err);
      if(waitingForDisableResponse&&err instanceof ApiError&&err.status===409&&err.code==='impact_changed'){
        setImpactReview('required');
        const next=currentSource.current.lifecycle==='draft'||currentSource.current.lifecycle==='enabled'?directImpact(err.details):null;setImpact(next);setImpactChanged(next!==null);
      }else{setImpact(null);if(operation==='disable')setImpactChanged(false);}
    }finally{if(current())setBusy(false);}
  }
  return <>
    <Space wrap>
      <Button onClick={startEdit}>编辑配置</Button>
      {source.lifecycle!=='disabled'&&<Button danger onClick={()=>{void inspect('disable');}}>停用</Button>}
      {source.lifecycle==='disabled'&&<Button danger onClick={()=>{void inspect('delete');}}>删除</Button>}
    </Space>
    <Modal title="编辑数据源" open={editing} onCancel={closeEdit} onOk={()=>{void save();}} confirmLoading={busy} okText="保存" cancelText="取消">
      <Form layout="vertical">
        <Form.Item label="名称" required><Input aria-label="编辑名称" value={name} maxLength={50} onChange={e=>setName(e.target.value)}/></Form.Item>
        <Form.Item label="说明"><Input.TextArea aria-label="编辑说明" value={description} maxLength={500} onChange={e=>setDescription(e.target.value)}/></Form.Item>
        {source.type!=='file'&&<>
          <Form.Item label="新完整配置（可选）" extra="留空保持原配置。不要将密码、令牌或其他凭证写入 JSON。"><Input.TextArea aria-label="新完整配置" value={config} autoSize={{minRows:4}} onChange={e=>setConfig(e.target.value)}/></Form.Item>
          <Form.Item label="凭证槽（可选）"><Input aria-label="编辑凭证槽" value={slot} onChange={e=>setSlot(e.target.value)}/></Form.Item>
          <Form.Item label="新凭证（可选）" extra="留空保持原凭证；不能回读旧值。"><Input.Password aria-label="新凭证" value={credential} autoComplete="new-password" onChange={e=>setCredential(e.target.value)}/></Form.Item>
        </>}
      </Form>
      {source.lifecycle==='enabled'&&<Alert type="info" message="修改已启用的数据库连接时，服务端先测试新配置；失败不会覆盖原配置。已启用 HTTP 接口的凭证或配置修改暂不支持。"/>}
      {validation&&<Alert type="warning" message={validation}/>}
      {error!==null&&<RequestError error={error}/>}
    </Modal>
    <Modal title={operation==='delete'?'删除数据源影响确认':'停用数据源影响确认'} open={operation!==null} confirmLoading={busy} onCancel={()=>{if(!busy){if(operation==='disable')disableGeneration.current+=1;setOperation(null);}}}
      onOk={()=>{void execute();}} okText={operation==='delete'?'确认删除':'确认停用'} cancelText="返回" okButtonProps={{danger:true,disabled:busy||!visibleImpact||visibleImpact.blocked||operation==='disable'&&impactReview==='required'||operation==='delete'&&confirmation!==source.name}}>
      {busy&&!visibleImpact&&<Typography.Paragraph>正在检查当前依赖…</Typography.Paragraph>}
      {operation==='disable'&&currentImpact&&impactChanged&&<Alert type="warning" message="影响清单已变化，请重新确认。"/>}
      {visibleImpact&&<>
        <Alert type={visibleImpact.blocked?'warning':'info'} message={visibleImpact.blocked?'当前存在阻断依赖，不能执行。':'当前未发现阻断依赖。服务器执行前会再核对。'} />
        <List size="small" dataSource={visibleImpact.items} renderItem={item=><List.Item>{item.name??'受保护依赖'} · {item.kind} · {item.effect}</List.Item>}/>
        {visibleImpact.truncated&&<Typography.Text type="secondary">影响清单已截断，请勿视为完整清单。</Typography.Text>}
        {operation==='delete'&&!visibleImpact.blocked&&<>
          <Typography.Paragraph>删除后将清除数据源凭证，不能直接撤回。不删除外部业务数据。请输入数据源名称确认。</Typography.Paragraph>
          <Input aria-label="输入数据源名称确认删除" value={confirmation} onChange={e=>setConfirmation(e.target.value)}/>
        </>}
      </>}
      {!busy&&operation&&(operation!=='disable'||impactReview==='original'||canDisable)&&(!visibleImpact||operation==='disable'&&impactReview==='required')&&<Button onClick={()=>{void inspect(operation);}}>重新检查当前影响</Button>}
      {currentImpact&&error!==null&&<RequestError error={error}/>}
    </Modal>
  </>;
}
