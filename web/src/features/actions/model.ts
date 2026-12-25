import type { components, paths } from '../../api/schema';
export type Action = components['schemas']['ActionOut'];
export type ActionInput = components['schemas']['Body'];
export type Run = paths['/api/v1/action-runs']['get']['responses'][200]['content']['application/json']['items'][number];
export type Preview = components['schemas']['PreviewOut'];
export type Source = components['schemas']['SourcesOut']['items'][number];
export const object = (value:unknown):Record<string,unknown> => value !== null && typeof value==='object' && !Array.isArray(value) ? value as Record<string,unknown> : {};
const TYPES = new Set(['string','integer','number','boolean','array']);
const FIELD_KEYS = new Set(['type','enum','const','minLength','maxLength','minimum','maximum','pattern','format','default','description','x-df-label','x-df-sensitive','items','maxItems','minItems']);
const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const validId=(id:string):boolean=>ID.test(id);
export function defaultInput(): ActionInput {return {key:'',name:'',description:'',source_id:'',target:{kind:'http',write_endpoint:''},params_schema:{type:'object',additionalProperties:false,properties:{},required:[]},confirm_template:'',irreversible:true,idempotency_key_template:'',max_affected_rows:null,timeout_seconds:10,agent_enabled:false};}
export function inputOf(a:Action):ActionInput {return {key:a.key,name:a.name,description:a.description,source_id:a.source.id,target:a.target,params_schema:a.params_schema,confirm_template:a.confirm_template,irreversible:a.irreversible,idempotency_key_template:a.idempotency_key_template,max_affected_rows:a.max_affected_rows,timeout_seconds:a.timeout_seconds,agent_enabled:a.agent_enabled};}
export function parsedObject(raw:string):Record<string,unknown>{if(raw.length>100_000)throw new Error('内容过长。');const value:unknown=JSON.parse(raw);if(value===null || typeof value!=='object'||Array.isArray(value))throw new Error('必须是 JSON 对象。');return value as Record<string,unknown>;}
export function validateSchema(schema:Record<string,unknown>,maxRows:number):void {
  if(schema.type!=='object'||schema.additionalProperties!==false||Object.keys(schema).some(key=>!['type','additionalProperties','properties','required','description'].includes(key)))throw new Error('参数定义必须是封闭的 JSON 对象。');
  const props=object(schema.properties);if(Object.keys(props).length>30||schema.properties!==undefined&&(typeof schema.properties!=='object'||schema.properties===null||Array.isArray(schema.properties)))throw new Error('最多 30 个参数。');
  const required=schema.required??[];if(!Array.isArray(required)||required.some(key=>typeof key!=='string'||!Object.hasOwn(props,key)))throw new Error('必填参数不存在。');
  function field(value:unknown,allowArray:boolean):void {
    const s=object(value);if(typeof s.type!=='string'||!TYPES.has(s.type)||Object.keys(s).some(key=>!FIELD_KEYS.has(key)))throw new Error('参数类型或字段不支持。');
    if(s.type==='string'&&(!Number.isInteger(s.maxLength)||Number(s.maxLength)<0||Number(s.maxLength)>1000))throw new Error('字符串必须设置 0–1000 的最大长度。');
    if(s.type==='array'){if(!allowArray||!Number.isInteger(s.maxItems)||Number(s.maxItems)<1||Number(s.maxItems)>maxRows)throw new Error('数组长度超限。');field(s.items,false);}
    if(s['x-df-sensitive']!==undefined&&typeof s['x-df-sensitive']!=='boolean')throw new Error('敏感标记必须是布尔值。');
  }
  for(const [key,value] of Object.entries(props)){if(!/^[a-z][a-z0-9_]{0,63}$/.test(key))throw new Error('参数 key 不合法。');field(value,true);}
}
export type Parameter = {key:string; label:string; kind:string; required:boolean; sensitive:boolean; schema:Record<string,unknown>};
export function parameters(schema:Record<string,unknown>):Parameter[]{const req=Array.isArray(schema.required)?schema.required:[];return Object.entries(object(schema.properties)).map(([key,val])=>{const s=object(val);return {key,label:typeof s['x-df-label']==='string'?s['x-df-label']:key,kind:typeof s.type==='string'?s.type:'',required:req.includes(key),sensitive:s['x-df-sensitive']===true,schema:s};});}
export function collectParams(schema:Record<string,unknown>, values:Record<string,string>):Record<string,unknown>{const result:Record<string,unknown>={};for(const p of parameters(schema)){const raw=values[p.key];if(raw===undefined){if(p.required&&!Object.hasOwn(p.schema,'default'))throw new Error(`缺少必填参数：${p.label}`);continue;}let value:unknown=raw;if(p.kind!=='string'){try{value=JSON.parse(raw) as unknown;}catch{throw new Error(`${p.label} 参数格式不合法。`);}}
  if((p.kind==='string'&&(typeof value!=='string'||value.length>Number(p.schema.maxLength)||value.length<Number(p.schema.minLength??0)))||(p.kind==='integer'&&!Number.isInteger(value))||(p.kind==='number'&&(typeof value!=='number'||!Number.isFinite(value)))||(p.kind==='boolean'&&typeof value!=='boolean')||(p.kind==='array'&&(!Array.isArray(value)||value.length>Number(p.schema.maxItems))))throw new Error(`${p.label} 参数类型或范围不合法。`);result[p.key]=value;}
  return result;
}
export function mayManage(action:Action,features:string[]):boolean{return features.includes('df.action.manage')&&action.my_actions?.includes('manage')===true;}
export function mayExecute(action:Action,run:Run,preview:Preview,user:string,now=Date.now()):boolean{return action.enabled&&action.my_actions?.includes('write')===true&&!run.trial&&run.channel==='web'&&run.status==='pending_confirmation'&&run.requested_by.id===user&&run.action.id===action.id&&run.action.version===action.version&&preview.action_run_id===run.id&&preview.irreversible===action.irreversible&&Date.parse(run.expires_at)>now&&Date.parse(preview.expires_at)>now;}
export function canCancel(run:Run,user:string,manage:boolean):boolean{return run.status==='pending_confirmation'&&(run.requested_by.id===user||manage);}
export const RUN_STATUS:Record<string,string>={pending_confirmation:'待确认',running:'执行中',succeeded:'成功',failed:'失败',unknown:'结果未知',expired:'已过期',canceled:'已取消',rejected:'已拒绝'};
export function sourceAllowed(s:Source):boolean{return s.allow_actions&&s.lifecycle==='enabled'&&['http_api','postgresql'].includes(s.type);}
export function writeEndpoints(s:Source|undefined):{value:string;label:string}[]{if(!s||s.config_redacted||!Array.isArray(s.config.write_endpoints))return [];return s.config.write_endpoints.map(object).filter(e=>typeof e.key==='string').map(e=>({value:String(e.key),label:typeof e.name==='string'?e.name:String(e.key)}));}
