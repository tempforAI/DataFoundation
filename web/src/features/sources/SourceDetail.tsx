import { Alert, Button, Card, Descriptions, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate, useParams } from 'react-router';
import { request } from '../../api/client';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { StatusLines } from './StatusLines';
import { SourceMutations } from './SourceMutations';
import { SourceObjects } from './SourceObjects';
import { SourceFileUpload } from './SourceFileUpload';
import type { Source, TestResult } from './types';
import { TYPE_NAMES } from './types';

export function SourceDetail(): ReactElement {
  const { id = '' } = useParams();
  const { me } = useSession();
  return <SourceDetailScope key={JSON.stringify([id, me.tenant?.id ?? '', me.user?.id ?? ''])} id={id} />;
}

function SourceDetailScope({ id }: { id: string }): ReactElement {
  const { me } = useSession();
  const nav = useNavigate();
  const result = useRequest<Source>('/sources/'+encodeURIComponent(id));
  const [error,setError] = useState<unknown>(null);
  const [busy,setBusy] = useState(false);
  const [test,setTest] = useState<TestResult|null>(null);
  const [discoveryJob,setDiscoveryJob] = useState<string|null>(null);
  const source=result.data;
  const manages=source!==null&&me.features.includes('df.source.manage')&&source.my_actions?.includes('manage')===true;
  async function mutate(action:'test'|'enable'|'discover'): Promise<void> {
    if(busy || !manages)return;setBusy(true);setError(null);
    try {
      if(action==='test')setTest(await request<TestResult>('POST','/sources/'+encodeURIComponent(id)+'/test',{body:{}}));
      else if(action==='enable') await request<Source>('POST','/sources/'+encodeURIComponent(id)+'/enable');
      else {const queued=await request<{job_id:string,discovery_id:string}>('POST','/sources/'+encodeURIComponent(id)+'/discover');setDiscoveryJob(queued.job_id);}
      result.retry();
    }catch(err){setError(err);}finally{setBusy(false);}
  }
  return <Space direction="vertical" size={16} style={{width:'100%'}}>
    <Link to="/sources">数据源</Link><Typography.Title level={2}>{source?.name??'数据源详情'}</Typography.Title>
    {result.error!==null&&<RequestError error={result.error} retry={result.retry}/>}
    {error!==null&&<RequestError error={error}/>}
    <Loading busy={result.busy}>{source&&<>
      <StatusLines source={source}/>
      <Descriptions bordered column={1} items={[
        {key:'key',label:'源键',children:source.key},
        {key:'type',label:'类型',children:TYPE_NAMES[source.type]??source.type},
        {key:'desc',label:'说明',children:source.description||'—'},
        {key:'owner',label:'负责人',children:source.owner.name},
        {key:'version',label:'配置版本',children:source.config_version},
        {key:'tested',label:'最近测试',children:source.connectivity.checked_at?businessTime(source.connectivity.checked_at,me.timezone,true):'—'},
        {key:'creds',label:'凭证状态',children:Object.values(source.credentials).some(c=>c.set)?'已配置（不可回读）':'未配置或不需要'},
      ]}/>
      {manages&&<Card title="连接与启用">
        {test&&<Alert type={test.ok?'success':'warning'} message={test.ok?'已存配置测试通过':'已存配置测试失败'} description={test.message}/>}
        <Space wrap><Button loading={busy} disabled={busy} onClick={()=>{void mutate('test');}}>测试已存配置</Button>
        {source.type==='postgresql'&&<Button disabled={busy||source.connectivity.needs_retest||source.connectivity.status!=='ok'||source.discovery.status==='running'} onClick={()=>{void mutate('discover');}}>发现表结构</Button>}
        {source.lifecycle!=='enabled'&&<Button type="primary" disabled={busy||source.connectivity.needs_retest||source.connectivity.status!=='ok'} onClick={()=>{void mutate('enable');}}>启用</Button>}</Space>
        {discoveryJob&&<Alert type="success" message="发现任务已提交" description={'任务编号：'+discoveryJob}/>}
        <SourceMutations source={source} onChanged={result.retry} onDeleted={()=>{void nav('/sources',{replace:true});}}/>
        {source.connectivity.needs_retest&&<Typography.Paragraph type="secondary">先通过当前版本配置测试，再启用。</Typography.Paragraph>}
      </Card>}
      {source.type==='postgresql'&&source.discovery.status==='succeeded'&&!source.discovery.truncated&&source.my_actions?.includes('discover')===true&&<SourceObjects key={source.id+':'+source.config_version+':'+source.discovery.last_seq} source={source} manages={manages} />}
    </>}</Loading>
    <SourceFileUpload id={id} source={source} ready={!result.busy && result.error === null}
      busy={busy} onBusy={(next) => { if (next) setError(null); setBusy(next); }} />
  </Space>;
}
