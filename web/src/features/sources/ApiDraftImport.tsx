import { Alert, Button, Input, Modal, Select, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { RequestError } from '../../shared/RequestState';

type Draft=components['schemas']['DraftOut'];
type Body=components['schemas']['DraftBody'];
function slot(content:Record<string,unknown>):string {
  const auth=content.auth;
  if(!auth||typeof auth!=='object'||Array.isArray(auth))return '';
  const value=(auth as Record<string,unknown>).secret;
  return typeof value==='string'&&/^[a-zA-Z][a-zA-Z0-9_]{0,63}$/.test(value)?value:'';
}
export function ApiDraftImport({onApply,disabled}:{onApply:(content:Record<string,unknown>,credentialSlot:string)=>void;disabled:boolean}):ReactElement{
  const [open,setOpen]=useState(false);const [document,setDocument]=useState('');const [base,setBase]=useState('');
  const [format,setFormat]=useState<NonNullable<Body['doc_format']>>('auto');
  const [draft,setDraft]=useState<Draft|null>(null);const [busy,setBusy]=useState(false);
  const [error,setError]=useState<unknown>(null);const [validation,setValidation]=useState('');
  function reset():void{setDocument('');setBase('');setFormat('auto');setDraft(null);setError(null);setValidation('');setOpen(false);}
  function changed():void{setDraft(null);setError(null);setValidation('');}
  async function generate():Promise<void>{
    if(busy||!open)return;
    if(!document.trim()||document.length>=60000){setValidation('请输入少于 60,000 字的接口文档。');return;}
    try{
      const value=new URL(base);
      if(!['https:','http:'].includes(value.protocol)||value.username||value.password||value.search||value.hash)throw new Error('invalid');
    }catch{setValidation('请明确填写不带凭证、查询参数或片段的 HTTP(S) 基地址。');return;}
    setBusy(true);setError(null);setValidation('');setDraft(null);
    try{
      const result=await request<Draft>('POST','/ai/connect/api-spec',{body:{document,base_url:base,doc_format:format,auth_type:'auto'}});
      setDraft(result);setDocument('');
    }catch(err){setError(err);}finally{setBusy(false);}
  }
  function apply():void {
    if(!draft?.content||busy||draft.status!=='pending')return;
    onApply(draft.content,slot(draft.content));reset();
  }
  return <>
    <Button disabled={disabled} onClick={()=>setOpen(true)}>从接口文档识别规格</Button>
    <Modal title="从文档生成接口草稿" open={open} width={800} onCancel={()=>{if(!busy)reset();}} footer={
      <Space><Button disabled={busy} onClick={reset}>返回</Button><Button loading={busy} onClick={()=>{void generate();}}>生成草稿</Button><Button type="primary" disabled={busy||!draft?.content||draft.status!=='pending'} onClick={apply}>采用草稿</Button></Space>
    }>
      <Space direction="vertical" style={{width:'100%'}}>
        <Alert type="info" message="文档只作为待分析材料，不采用其中服务器地址或凭证示例。若部署已配置真实模型，生成可能消耗本机构模型用量预算。请移除文档中的真实密钥。此步骤不新建数据源、不执行客户写入。"/>
        <label>实际接口基地址<Input value={base} maxLength={500} disabled={busy} placeholder="https://api.example.com/v1" onChange={e=>{setBase(e.target.value);changed();}}/></label>
        <label>文档格式<Select value={format} disabled={busy} style={{width:'100%'}} options={[{value:'auto',label:'自动识别'},{value:'openapi',label:'OpenAPI/Swagger JSON/YAML'},{value:'text',label:'自由文本'}]} onChange={v=>{setFormat(v);changed();}}/></label>
        <label>接口文档<Input.TextArea value={document} disabled={busy} maxLength={59999} autoSize={{minRows:6,maxRows:14}} spellCheck={false} onChange={e=>{setDocument(e.target.value);changed();}}/></label>
        {validation&&<Alert type="warning" message={validation}/>}
        {error!==null&&<RequestError error={error}/>}
        {draft&&<Space direction="vertical" style={{width:'100%'}}>
          <Typography.Text>草稿编号：{draft.id} · {draft.ai.provider}{draft.ai.degraded?'（规则降级：'+draft.ai.degraded.reason+'）':''}</Typography.Text>
          <Alert type="warning" message="逐项核对生成的地址、方式、分页、字段及认证槽。采用草稿只填入编辑器，凭证要手工填写，之后仍需明确测试和保存。"/>
          <pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',maxHeight:320,overflowY:'auto'}}>{JSON.stringify(draft.content,null,2)}</pre>
        </Space>}
      </Space>
    </Modal>
  </>;
}
