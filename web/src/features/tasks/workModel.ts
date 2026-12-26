import type { components } from '../../api/schema';
export const WORK_CHANGED='df-work-changed';
export type Job=components['schemas']['JobView'];
export type Jobs=components['schemas']['JobsPage'];
export type Notification=components['schemas']['Notification'];
export type Notifications=components['schemas']['NotificationsPage'];
const UUID='[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}';
export const validId=(value:string):boolean=>new RegExp(`^${UUID}$`).test(value);
/** Exactly the mounted, same-origin internal routes supported by the server. */
export function safeWorkLink(value:string|null):string|null{
 if(!value)return null;
 if(new RegExp(`^/app/(sources|datasets|file-versions)/${UUID}$`).test(value)||new RegExp(`^/app/tasks\\?job=${UUID}$`).test(value))return value.slice(4);
 return null;
}
export const STATUS:Record<Job['status'],string>={pending:'排队',running:'运行',done:'成功',failed:'失败',canceled:'已取消'};
export const KIND:Record<string,string>={source_discovery:'数据源发现',file_ingest:'文件解析或落地',export_run:'查询导出',audit_export_run:'审计导出',ai_catalog:'智能编目',ai_api_spec:'接口识别',ai_quality_suggest:'质量建议',action_execute:'动作执行',master_sync:'主数据同步',sync_run:'同步',model_run:'建模'};
export function workQuery(mine:boolean,status:string,kind:string,target:string,start:string,end:string,page:number):string{
 const params=new URLSearchParams({mine:String(mine),limit:'30',offset:String((page-1)*30)});
 if(status)params.set('status',status);if(kind)params.set('kind',kind);if(target){if(!validId(target))throw new Error('对象编号必须为 UUID。');params.set('target_id',target);}
 const from=start?new Date(start):null,to=end?new Date(end):null;
 if(from&&!Number.isFinite(from.getTime())||to&&!Number.isFinite(to.getTime())||from&&to&&from>=to)throw new Error('时间范围不合法。');
 if(from)params.set('from',from.toISOString());if(to)params.set('to',to.toISOString());return params.toString();
}
