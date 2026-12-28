import { Alert, Button, Card, List, Modal, Pagination, Space, Tag, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import type { components } from '../../api/schema';
import { request } from '../../api/client';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';

type Suggestion=components['schemas']['SuggestionOut'];
type SuggestionsResponse=components['schemas']['Suggestions'];
function text(value:unknown):string{
  if(value===null||value===undefined)return '—';
  if(typeof value==='string'||typeof value==='number'||typeof value==='boolean')return String(value);
  return '（结构化值）';
}
export function Suggestions():ReactElement{
  const {me}=useSession();
  const [page,setPage]=useState(1);
  const result=useRequest<SuggestionsResponse>('/catalog/suggestions?status=pending&limit=50'+(page===1?'':'&offset='+((page-1)*50)));
  if(result.data!==null&&page>1&&(page-1)*50>=result.data.total)setPage(1);
  const [active,setActive]=useState<{item:Suggestion;accept:boolean}|null>(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState<unknown>(null);
  async function decide():Promise<void>{
    if(!active||busy)return;setBusy(true);setError(null);
    try{await request<Suggestion>('POST','/catalog/suggestions/'+encodeURIComponent(active.item.id)+(active.accept?'/accept':'/reject'));setActive(null);if(page===1)result.retry();else setPage(1);}
    catch(err){setError(err);}finally{setBusy(false);}
  }
  return <Space direction="vertical" style={{width:'100%'}}>
    <Typography.Title level={2}>编目建议</Typography.Title>
    {me.ai.provider==='fake'&&<Alert type="info" message="规则测试桩与确定性规则生成的候选，仍需人工复核。"/>}
    {result.error!==null&&<RequestError error={result.error} retry={result.retry}/>}
    <Loading busy={result.busy}>{result.data&&<Card title={'待确认建议 · '+result.data.total}><List dataSource={result.data.items} locale={{emptyText:'没有待处理的编目建议'}}
      renderItem={item=><List.Item><Space direction="vertical" style={{width:'100%'}}>
        <Typography.Text strong>{item.dataset.name}{item.column_name?' · '+item.column_name:''}</Typography.Text>
        <Space><Tag>{item.field}</Tag><Tag>{item.source==='rule'?'规则':'模型'}</Tag></Space>
        <Typography.Text>当前：{text(item.current_value)} · 建议：{text(item.suggested_value)}</Typography.Text>
        <Typography.Text type="secondary">{item.evidence}</Typography.Text>
        <Space><Button type="primary" onClick={()=>{setError(null);setActive({item,accept:true});}}>采纳</Button><Button onClick={()=>{setError(null);setActive({item,accept:false});}}>拒绝</Button></Space>
      </Space></List.Item>}/><Pagination current={page} total={result.data.total} pageSize={50} showSizeChanger={false} hideOnSinglePage onChange={setPage}/></Card>}</Loading>
    <Modal open={active!==null} title={active?.accept?'确认采纳建议':'确认拒绝建议'} onCancel={()=>{if(!busy)setActive(null);}} onOk={()=>{void decide();}} confirmLoading={busy} okText="确认" cancelText="返回">
      <Typography.Paragraph>仅处理该条建议；服务器将重新验证当前授权与源版本。</Typography.Paragraph>
      {active&&<Typography.Paragraph>{active.item.dataset.name} · {active.item.field} → {text(active.item.suggested_value)}</Typography.Paragraph>}
      {error!==null&&<RequestError error={error}/>}
    </Modal>
  </Space>;
}
