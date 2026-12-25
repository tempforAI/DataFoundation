import { Alert, Button, Card, Descriptions, InputNumber, Space, Table, Tag, Typography } from 'antd';
import { useCallback,useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components } from '../../api/schema';
import { useSession,useUnsaved } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading,RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';

type Limits=components['schemas']['LimitsView'];
type Override=components['schemas']['Override'];
type Editable=components['schemas']['EditableOverrides'];
type Usage=components['schemas']['UsageView'];
type Channel='web'|'sql'|'export';
const CHANNELS:Channel[]=['web','sql','export'];
const NAMES:Record<string,string>={web:'页面预览（最多20行）',sql:'SQL 控制台',export:'查询导出',agent:'智能体 SQL（只读）',dashboard:'面板（未启用）'};
const FIELDS=['max_rows','timeout_seconds','max_bytes'] as const;
const LABELS:Record<(typeof FIELDS)[number],string>={max_rows:'最大行数',timeout_seconds:'超时（秒）',max_bytes:'最大字节数'};
export function bytes(value:number|null|undefined):string {if(value===null||value===undefined||!Number.isFinite(value)||value<0)return '—';if(value===0)return '0 B';if(value<1024)return `${value} B`;if(value<1024**2)return `${(value/1024).toFixed(1)} KiB`;if(value<1024**3)return `${(value/1024**2).toFixed(1)} MiB`;return `${(value/1024**3).toFixed(2)} GiB`;}
export function initialLimits(info:Limits):Editable {return Object.fromEntries(CHANNELS.map(key=>[key,info.tenant[key]??null])) as Editable;}
export function limitsInput(draft:Editable,info:Limits):components['schemas']['LimitInput'] {
 const result:Editable={};
 for(const channel of CHANNELS){if(!info.editable_channels.includes(channel))throw new Error('当前渠道不可编辑。');const max=info.platform[channel],min=info.minimum[channel];if(!max||!min)throw new Error('服务端未提供真实限额范围。');const override=draft[channel];const normalized:Override={};
   for(const field of FIELDS){const value=override?.[field];if(value===null||value===undefined)continue;if(!Number.isInteger(value)||value<min[field]||value>max[field])throw new Error(`${NAMES[channel]} ${LABELS[field]} 超出允许范围。`);normalized[field]=value;}
   result[channel]=Object.keys(normalized).length?normalized:null;
 }
 return {tenant:result};
}
function LimitsForm({info,reload}:{info:Limits;reload:()=>void}):ReactElement {
 const [draft,setDraft]=useState<Editable>(()=>initialLimits(info));const [current,setCurrent]=useState(info);const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);const [validation,setValidation]=useState('');const [saved,setSaved]=useState(false);
 const dirty=JSON.stringify(draft)!==JSON.stringify(initialLimits(current));const unsaved=useCallback(()=>dirty?({editor:'form' as const}):null,[dirty]);useUnsaved(unsaved);
 function update(channel:Channel,field:(typeof FIELDS)[number],value:number|null):void {setDraft(prev=>({...prev,[channel]:{...prev[channel],[field]:value}}));setSaved(false);setValidation('');}
 async function save():Promise<void>{if(busy||!dirty)return;setSaved(false);setError(null);setValidation('');try{const body=limitsInput(draft,current);setBusy(true);const result=await request<Limits>('PUT','/settings/limits',{body});setCurrent(result);setDraft(initialLimits(result));setSaved(true);reload();}catch(err){setError(err);if(err instanceof Error)setValidation(err.message);}finally{setBusy(false);}}
 const rows=CHANNELS.flatMap(channel=>FIELDS.map(field=>({channel,field,key:`${channel}:${field}`})));
 return <Space direction="vertical" style={{width:'100%'}}><Alert type="info" message="租户限额只能低于或等于真实平台上限；留空表示使用平台值。保存后服务端即时执行。" showIcon/>
 {current.unsupported_existing&&<Alert type="warning" message="检测到历史不支持或无效配置。未开放渠道不参与编辑；已有历史覆盖保留，不被本次保存偷偷改写。"/>}
 {error!==null&&<RequestError error={error}/>}{validation&&<Alert type="warning" message={validation}/>} {saved&&<Alert type="success" message="服务端已保存租户限额。"/>}
 <Table size="small" rowKey="key" pagination={false} dataSource={rows} columns={[
  {title:'渠道',render:(_:unknown,row)=>NAMES[row.channel]},{title:'项目',render:(_:unknown,row)=>LABELS[row.field]},
  {title:'真实平台上限',render:(_:unknown,row)=>{const value=current.platform[row.channel]?.[row.field];return row.field==='max_bytes'?bytes(value):value??'—';}},
  {title:'租户覆盖',render:(_:unknown,row)=><InputNumber<number> aria-label={`${NAMES[row.channel]} ${LABELS[row.field]}`} disabled={busy||!current.editable_channels.includes(row.channel)||current.platform[row.channel]===undefined||current.minimum[row.channel]===undefined} placeholder="使用平台值" value={draft[row.channel]?.[row.field]??null} min={current.minimum[row.channel]?.[row.field]??1} max={current.platform[row.channel]?.[row.field]??1} step={1} onChange={value=>update(row.channel,row.field,value)} style={{width:'100%'}}/>},
  {title:'已保存有效值',render:(_:unknown,row)=>{const value=current.tenant[row.channel]?.[row.field]??current.platform[row.channel]?.[row.field];return row.field==='max_bytes'?bytes(value):value??'—';}},
 ]}/><Space><Button type="primary" loading={busy} disabled={!dirty} onClick={()=>{void save();}}>保存租户限额</Button><Button disabled={busy||!dirty} onClick={()=>{setDraft(initialLimits(current));setValidation('');setError(null);}}>还原未保存修改</Button></Space>
 <Card size="small" title="暂不支持或未装配的限制"><Table pagination={false} size="small" rowKey="key" dataSource={['agent','dashboard','concurrency_per_member'].map(key=>({key}))} columns={[{title:'范围',render:(_:unknown,row)=>NAMES[row.key]??'租户动态并发'},{title:'现有平台界限',render:(_:unknown,row)=>{const bound=current.platform[row.key];return bound?`${bound.max_rows} 行 / ${bound.timeout_seconds}s / ${bytes(bound.max_bytes)}`:'—';}},{title:'说明',render:(_:unknown,row)=>current.read_only_reasons[row.key]??'未确认'}]}/></Card>
 </Space>;
}
export function GeneralSettings():ReactElement {
 const {me}=useSession();const limits=useRequest<Limits>('/settings/limits');const usage=useRequest<Usage>('/settings/usage');
 return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>基本设置与限额</Typography.Title><Descriptions bordered size="small" column={1} items={[{key:'tenant',label:'本机构',children:me.tenant.name},{key:'tz',label:'业务时区（主程序）',children:me.timezone},{key:'week',label:'周起始日（当前默认）',children:me.week_start==='monday'?'星期一':'星期日'}]}/>
 {limits.error!==null?<RequestError error={limits.error} retry={limits.retry}/>:<Loading busy={limits.busy}>{limits.data&&<Card title="查询和导出限额"><LimitsForm key={JSON.stringify(limits.data.tenant)} info={limits.data} reload={limits.retry}/><Typography.Paragraph type="secondary">访问审计保留期：{limits.data.access_log_retention_days} 天（部署配置，只读）。</Typography.Paragraph></Card>}</Loading>}
 {usage.error!==null?<RequestError error={usage.error} retry={usage.retry}/>:<Loading busy={usage.busy}>{usage.data&&<Card title="存储用量（只读）"><Descriptions column={1} bordered size="small" items={[
  {key:'file',label:'文件已记录用量',children:bytes(usage.data.file_bytes_used)},{key:'quota',label:'文件配额',children:usage.data.file_quota_bytes===null?'未设配额':bytes(usage.data.file_quota_bytes)},
  {key:'record',label:'最近元数据更新时间',children:usage.data.usage_updated_at?businessTime(usage.data.usage_updated_at,me.timezone,true):'未记录'},
  {key:'lake',label:'湖仓',children:usage.data.lake_enabled?<Tag color="green">启用</Tag>:<Tag>当前未启用 / 暂无计量</Tag>},
  {key:'lrows',label:'湖仓表数与上限',children:usage.data.lake_enabled&&usage.data.lake_table_count!==null?`${usage.data.lake_table_count} / ${usage.data.lake_table_limit??'未知'}`:'—'},
  {key:'lbytes',label:'湖仓用量与配额',children:usage.data.lake_enabled?`${bytes(usage.data.lake_bytes_used)} / ${usage.data.lake_quota_bytes===null?'未设':bytes(usage.data.lake_quota_bytes)}`:'—'},
 ]}/><Typography.Paragraph type="secondary">文件用量是服务端已记录的租户元数据计量，不等同于实时磁盘扫描。</Typography.Paragraph></Card>}</Loading>}
 </Space>;
}
