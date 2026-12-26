import { Alert, Card, Descriptions, List, Space, Tag, Typography } from 'antd';
import type { ReactElement } from 'react';
import type { components } from '../../api/schema';
import { businessTime } from '../../shared/format';
import { Loading,RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { useSession } from '../../app/session';

type Connection=components['schemas']['ConnectionView'];
const PAIR:Record<string,string>={unpaired:'未配对',paired:'已配对',incompatible:'协议不兼容',disabled:'扩展已停用',invalid_client:'客户端凭证失效'};
const INSTALL:Record<string,string>={active:'有效',disabled:'停用',revoked:'已撤销'};
export function ConnectionSettings():ReactElement {
 const {me}=useSession();const result=useRequest<Connection>('/system/connection');const d=result.data;
 return <Space direction="vertical" size={16} style={{width:'100%'}}><Typography.Title level={2}>对接状态</Typography.Title><Typography.Paragraph type="secondary">仅展示服务端记录的配对、当前机构安装和组织同步事实；不会显示凭证、完整地址或外呼规则内容。</Typography.Paragraph>
 {result.error!==null?<RequestError error={result.error} retry={result.retry}/>:<Loading busy={result.busy}>{d&&<>
 <Card title="主程序配对"><Descriptions column={1} bordered size="small" items={[
 {key:'state',label:'状态',children:<Tag color={d.pairing.state==='paired'?'green':'orange'}>{PAIR[d.pairing.state]??'未确认'}</Tag>},
 {key:'host',label:'主机名',children:d.pairing.zens_host??'未记录'}, {key:'version',label:'协议版本',children:d.pairing.protocol_version??'未记录'},
 {key:'paired',label:'配对时间',children:d.pairing.paired_at?businessTime(d.pairing.paired_at,me.timezone,true):'未记录'},
 {key:'err',label:'最近记录错误',children:d.pairing.last_error_code==='recorded_failure'?'其他已记录失败（原始内容不展示）':d.pairing.last_error_code??'无已记录错误'},
 {key:'https',label:'本部署公开地址',children:<Tag color={d.https?'green':'orange'}>{d.https?'HTTPS 配置':'HTTP 配置'}</Tag>},
 {key:'egress',label:'本机构当前外呼放行例外',children:d.egress_exception_exists?'存在（规则内容不展示）':'无已记录有效例外'},
 ]}/>{!d.https&&<Alert type="warning" message="当前公开地址配置未使用 HTTPS。该标记反映部署配置，不是证书或链路探测。"/>}</Card>
 <Card title="组织快照"><Descriptions column={1} bordered size="small" items={[
 {key:'tz',label:'业务时区',children:d.timezone??'未记录'},{key:'authz',label:'权限版本',children:d.org_snapshot.authz_version??'未记录'},
 {key:'sync',label:'可信同步时间',children:d.org_snapshot.synced_at?businessTime(d.org_snapshot.synced_at,me.timezone,true):'未记录'},
 {key:'stale',label:'同步距今',children:d.org_snapshot.stale_seconds===null?'未知':`${d.org_snapshot.stale_seconds} 秒`},{key:'members',label:'快照成员数',children:d.org_snapshot.member_count??'未记录'},
 ]}/>{d.org_snapshot.stale_seconds===null?<Alert type="warning" message="没有可信同步时间，无法确认组织快照新鲜度。"/>:d.org_snapshot.stale_seconds>900?<Alert type="error" message="组织同步超过15分钟，成员访问可能被拒绝。"/>:null}</Card>
 <Card title="本机构安装与批准范围"><Descriptions column={1} bordered size="small" items={[{key:'status',label:'安装状态',children:d.installation.status===null?'未记录':INSTALL[d.installation.status]??'未确认'},{key:'scopes',label:'批准范围',children:d.installation.scopes.length?<Space wrap>{d.installation.scopes.map(scope=><Tag key={scope}>{scope}</Tag>)}</Space>:'无已记录批准范围'},{key:'missing',label:'已请求但当前未批准',children:d.installation.missing_scopes.length?<Space wrap>{d.installation.missing_scopes.map(scope=><Tag color="orange" key={scope}>{scope}</Tag>)}</Space>:'无已记录缺失项'}]}/>
 {!d.installation.scopes.includes('notify.send')&&<Typography.Paragraph type="secondary">当前安装未记录 notify.send 批准，不能据此承诺通过主程序投递通知。</Typography.Paragraph>}</Card>
 <Card title="最近已记录的失败"><List dataSource={d.recent_failures} locale={{emptyText:'没有已记录失败，不代表已完成健康探测。'}} renderItem={failure=><List.Item><Typography.Text>{failure.category==='pairing'?'配对/连接':'组织快照'}</Typography.Text><Typography.Text>{businessTime(failure.at,me.timezone,true)}</Typography.Text></List.Item>}/></Card>
 </>}</Loading>}
 </Space>;
}
