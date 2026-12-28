import { Alert, Button, Card, Drawer, Form, Input, Pagination, Select, Space, Table, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { AuditExportControl } from './Export';
import { auditRange, initialAuditRange, inputMinute } from './auditTime';

type AccessLog = components['schemas']['AccessLogEntry'];
type AccessDetail = components['schemas']['AccessDetail'];
type Operation = components['schemas']['OperationLogEntry'];
type AccessPage = components['schemas']['AccessPage'];
type OperationsPage = components['schemas']['OperationPage'];
type Integrity = components['schemas']['IntegrityView'];
type Filters = Record<string,string>;
const PAGE = 50;
const statuses = [ ['ok','成功'], ['denied','拒绝'], ['rejected','语法拒绝'], ['error','出错'], ['timeout','超时'], ['cancelled','已取消'] ];
const options = (values: string[][]): {value:string;label:string}[] => values.map(([value,label]) => ({value:value ?? '',label:label ?? ''}));
const labels = new Map(statuses.map(([key,label]) => [key,label]));
export function filterQuery(filters: Filters, page: number, timezone = 'UTC'): string {
  const range = auditRange(filters.from ?? '', filters.to ?? '', timezone);
  const query = new URLSearchParams({...range,limit:String(PAGE),offset:String((page-1)*PAGE)});
  for (const [key,value] of Object.entries(filters)) if (key !== 'from' && key !== 'to' && value.trim()) query.set(key,value.trim());
  return query.toString();
}
function AuditIntegrity(): ReactElement {
  const { me } = useSession();
  const result = useRequest<Integrity>('/audit/integrity');
  if (result.error !== null) return <RequestError error={result.error} retry={result.retry}/>;
  if (result.busy || result.data === null) return <Loading busy={result.busy}>正在读取审计校验记录</Loading>;
  const check = result.data.latest_check;
  if (check === null || check.status === 'unverified') return <Alert type="warning" showIcon message="尚无完整的双链锚定校验结果" description="不代表校验通过。"/>;
  if (check.status === 'mismatch' || check.status === 'error') return <Alert type="error" showIcon message={check.status === 'mismatch' ? '审计校验发现不一致，请联系部署人员' : '最近一次审计校验失败，请联系部署人员'} description={check.first_bad_anchor_id ?? undefined}/>;
  return <Alert type="success" showIcon message={`最近一次锚定校验：通过 · ${check.checked_at ? businessTime(check.checked_at,me.timezone) : '—'}`} description={`检查 ${check.anchors_checked} 个锚；仅表示已记录的校验结果。`}/>;
}
function AuditFilters({access, timezone, values, onChange, submit, error}: {access:boolean;timezone:string;values:Filters;onChange:(values:Filters)=>void;submit:()=>void;error:string}): ReactElement {
  const update=(key:string,value:string): void => onChange({...values,[key]:value});
  const field=(key:string,label:string): ReactElement => <Form.Item label={label}><Input aria-label={label} value={values[key] ?? ''} maxLength={128} allowClear onChange={event=>update(key,event.target.value)}/></Form.Item>;
  const select=(key:string,label:string,valuesList:string[][]): ReactElement => <Form.Item label={label}><Select aria-label={label} allowClear value={values[key] || null} options={options(valuesList)} style={{minWidth:130}} onChange={value=>update(key,value ?? '')}/></Form.Item>;
  return <Card size="small"><Form layout="vertical" onFinish={submit}>
    <Typography.Paragraph type="secondary">时间筛选和结果均按业务时区 {timezone} 显示。</Typography.Paragraph>
    <Space wrap align="start"><Form.Item label="起始时间"><Input aria-label="起始时间" type="datetime-local" value={inputMinute(values.from,timezone)} onChange={event=>update('from',event.target.value)}/></Form.Item>
      <Form.Item label="结束时间"><Input aria-label="结束时间" type="datetime-local" value={inputMinute(values.to,timezone)} onChange={event=>update('to',event.target.value)}/></Form.Item></Space>
    <Space wrap align="start">{access ? <>
      {select('principal_kind','主体类型',[['member','成员'],['app','应用'],['system','系统']])}{field('principal_id','主体编号')}
      {select('channel','渠道',[['web','页面'],['sql','SQL'],['agent','智能体'],['dashboard','面板'],['open_api','数据接口'],['job','任务']])}
      {select('origin','来源',[['console','控制台'],['semantic','语义'],['dashboard','面板'],['agent_tool','智能体工具'],['open_api','数据接口'],['ai_generated','AI 生成'],['preview','预览']])}
      {field('dataset_id','数据集 UUID')}{select('status','状态',statuses)}{field('error_code','错误码')}{field('turn_id','回合 UUID')}{field('request_id','请求 UUID')}
    </> : <>{field('actor_id','执行人编号')}{field('action','操作类型')}{field('target','对象 类型:编号')}{field('outcome','结果')}</>}
    </Space><Button type="primary" htmlType="submit">查询审计</Button>{error && <Alert type="warning" message={error}/>}</Form></Card>;
}
function useAuditFilters(timezone: string): {draft:Filters; setDraft:(values:Filters)=>void; query:string|null; page:number; setPage:(page:number)=>void; submit:()=>void; error:string} {
  const [draft,setDraft] = useState<Filters>(()=>{try{return initialAuditRange(timezone);}catch{return {};}});
  const [active,setActive] = useState(draft); const [page,setPage] = useState(1); const [error,setError] = useState('');
  let query: string | null = null;
  try { query = filterQuery(active,page,timezone); } catch { /* Keep a read disabled without a usable business timezone and range. */ }
  const submit=():void=>{
    try {
      const range=auditRange(draft.from ?? '',draft.to ?? '',timezone);
      const applied={...draft,...range};
      setActive(applied);setDraft(applied);setPage(1);setError('');
    }catch(err){setError(err instanceof Error ? err.message : '时间范围不合法');}
  };
  return {draft,setDraft,query,page,setPage,submit,error:error || (query===null?'无法确定业务时区或时间范围。':'')};
}
function Meta({title,value}: {title:string;value:unknown}): ReactElement {
  return <Card size="small" title={title}><pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',margin:0}}>{value === null || value === undefined ? '—' : JSON.stringify(value,null,2)}</pre></Card>;
}
export function AccessAudit(): ReactElement {
  const { me } = useSession(); const f=useAuditFilters(me.timezone);
  const list=useRequest<AccessPage>(f.query===null?null:'/audit/access?'+f.query);
  const [selected,setSelected]=useState<AccessLog|null>(null); const [detail,setDetail]=useState<AccessDetail|null>(null);
  const [detailError,setDetailError]=useState<unknown>(null);const [busy,setBusy]=useState(false);const ctrl=useRef<AbortController|null>(null);
  useEffect(()=>()=>ctrl.current?.abort(),[]);
  function close():void {ctrl.current?.abort();setSelected(null);setDetail(null);setDetailError(null);setBusy(false);}
  async function show(row:AccessLog):Promise<void> {
    ctrl.current?.abort();const requestCtrl=new AbortController();ctrl.current=requestCtrl;setSelected(row);setDetail(null);setDetailError(null);setBusy(true);
    try {const value=await request<AccessDetail>('GET',`/audit/access/${encodeURIComponent(row.id)}?at=${encodeURIComponent(row.occurred_at)}`,{signal:requestCtrl.signal});if(!requestCtrl.signal.aborted)setDetail(value);}
    catch(err){if(!requestCtrl.signal.aborted)setDetailError(err);}finally{if(!requestCtrl.signal.aborted)setBusy(false);}
  }
  return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>访问审计</Typography.Title><AuditIntegrity/>
    {f.query!==null&&<AuditExportControl kind="access" query={f.query}/>}<AuditFilters timezone={me.timezone} access values={f.draft} onChange={f.setDraft} submit={()=>{close();f.submit();}} error={f.error}/>
    {list.error !== null ? <RequestError error={list.error} retry={list.retry}/> : <Loading busy={list.busy}><Table rowKey="id" size="small" pagination={false} dataSource={list.data?.items ?? []} scroll={{x:'max-content'}} columns={[
      {title:'时间',render:(_:unknown,row:AccessLog)=>businessTime(row.occurred_at,me.timezone,true)},
      {title:'主体',render:(_:unknown,row:AccessLog)=>row.principal.name || row.principal.id}, {title:'渠道',dataIndex:'channel'}, {title:'来源',dataIndex:'origin'},
      {title:'数据集',render:(_:unknown,row:AccessLog)=>row.datasets.map(item=>item.name).filter(Boolean).join('、') || '—'},
      {title:'行数',dataIndex:'rows_returned'}, {title:'截断',render:(_:unknown,row:AccessLog)=>row.truncated ? '是':'否'}, {title:'耗时(ms)',dataIndex:'duration_ms'},
      {title:'状态',render:(_:unknown,row:AccessLog)=><Tag color={row.status==='ok'?'green':'orange'}>{labels.get(row.status) ?? row.status}</Tag>},
      {title:'详情',render:(_:unknown,row:AccessLog)=><Button type="link" onClick={()=>{void show(row);}}>查看详情</Button>},
    ]}/><Pagination current={f.page} pageSize={PAGE} total={list.data?.total ?? 0} showSizeChanger={false} onChange={f.setPage}/></Loading>}
    <Drawer open={selected!==null} title="访问审计详情" onClose={close} size="large"><Space direction="vertical" style={{width:'100%'}}>
      {detailError !== null && <RequestError error={detailError}/>}{busy && <Loading busy={busy}>读取详情</Loading>}
      {detail && <><Alert type="warning" message="SQL 原文可能含查询人手写的敏感字面量，请勿外传。" showIcon/>
        <Meta title="SQL 原文（凭证已脱敏）" value={detail.sql_text}/><Meta title="原始和改写摘要（哈希，不含改写 SQL）" value={{sql_hash:detail.sql_hash,rewritten_hash:detail.rewritten_hash}}/>
        <Meta title="数据集和引用列（仅可见、脱敏）" value={{datasets:detail.datasets,columns:detail.columns}}/><Meta title="授权、行条件及本体可见性" value={{grants:detail.grants,row_filters:detail.row_filters,inherit:detail.inherit}}/>
        <Meta title="版本与关联信息" value={{authz_version:detail.authz_version,policy_version:detail.policy_version,agent_turn_id:detail.agent_turn_id,agent_tool:detail.agent_tool,agent_key:detail.agent_key,agent_version:detail.agent_version,agent_trial:detail.agent_trial,request_id:detail.request_id,client_ip:detail.client_ip,result_refs:detail.result_refs,metrics:detail.metrics,cache_hit:detail.cache_hit}}/></>}
    </Space></Drawer>
  </Space>;
}
export function OperationsAudit(): ReactElement {
  const {me}=useSession();const f=useAuditFilters(me.timezone); const list=useRequest<OperationsPage>(f.query===null?null:'/audit/operations?'+f.query);
  const [selected,setSelected]=useState<Operation|null>(null);
  return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>操作审计</Typography.Title><AuditIntegrity/>
    {f.query!==null&&<AuditExportControl kind="operations" query={f.query}/>}<AuditFilters timezone={me.timezone} access={false} values={f.draft} onChange={f.setDraft} submit={()=>{setSelected(null);f.submit();}} error={f.error}/>
    {list.error!==null?<RequestError error={list.error} retry={list.retry}/>:<Loading busy={list.busy}><Table size="small" rowKey="id" dataSource={list.data?.items ?? []} pagination={false} scroll={{x:'max-content'}} columns={[
      {title:'时间',render:(_:unknown,row:Operation)=>businessTime(row.occurred_at,me.timezone,true)}, {title:'执行人',render:(_:unknown,row:Operation)=>row.actor.name||row.actor.id||row.actor.kind},
      {title:'动作',dataIndex:'action'}, {title:'对象',render:(_:unknown,row:Operation)=>row.target.name||`${row.target.type}:${row.target.id}`},{title:'结果',dataIndex:'outcome'},
      {title:'详情',render:(_:unknown,row:Operation)=><Button type="link" onClick={()=>setSelected(row)}>查看详情</Button>},
    ]}/><Pagination current={f.page} pageSize={PAGE} total={list.data?.total??0} showSizeChanger={false} onChange={f.setPage}/></Loading>}
    <Drawer open={selected!==null} onClose={()=>setSelected(null)} title="操作审计详情" size="large">{selected&&<Space direction="vertical" style={{width:'100%'}}><Alert type="info" message="只展示服务端裁剪后的变更元数据；凭证、原始参数及敏感值不显示。"/><Meta title="变更前" value={selected.before}/><Meta title="变更后" value={selected.after}/><Meta title="详情" value={selected.detail}/><Meta title="请求与回合编号" value={{request_id:selected.request_id,turn_id:selected.turn_id}}/></Space>}</Drawer>
  </Space>;
}
