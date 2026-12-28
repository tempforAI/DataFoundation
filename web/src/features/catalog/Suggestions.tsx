import { Alert, Button, Card, List, Modal, Pagination, Space, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useSearchParams } from 'react-router';
import type { components } from '../../api/schema';
import { request } from '../../api/client';
import { useSession } from '../../app/session';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { DatasetSuggestionReview } from './DatasetSuggestionReview';

type Suggestion=components['schemas']['SuggestionOut'];
type SuggestionsResponse=components['schemas']['Suggestions'];
function text(value:unknown):string{
  if(value===null||value===undefined)return '—';
  if(typeof value==='string'||typeof value==='number'||typeof value==='boolean')return String(value);
  return '（结构化值）';
}
function GlobalSuggestions():ReactElement{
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

const DATASET_ID=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
type ScopedState={key:string;data:SuggestionsResponse|null;error:unknown;pending:boolean};

function matchesDataset(data:SuggestionsResponse,datasetId:string):boolean{
  if(data===null||typeof data!=='object')return false;
  return Number.isSafeInteger(data.total)&&data.total>=0&&Array.isArray(data.items)
    &&data.items.length<=50&&data.items.length<=data.total
    &&data.items.every(item=>item?.dataset?.id===datasetId&&item.status==='pending');
}

function ScopedSuggestions({datasetId}:{datasetId:string}):ReactElement{
  const {me}=useSession();
  const [page,setPage]=useState(1);
  const [attempt,setAttempt]=useState(0);
  const requestKey=JSON.stringify([datasetId,page,attempt]);
  const [state,setState]=useState<ScopedState>(()=>({key:requestKey,data:null,error:null,pending:true}));
  const version=useRef(0);
  const path='/catalog/suggestions?dataset_id='+encodeURIComponent(datasetId)+'&status=pending&limit=50'+(page===1?'':'&offset='+((page-1)*50));
  useEffect(()=>{
    const sequence=++version.current;
    const ctrl=new AbortController();
    void request<SuggestionsResponse>('GET',path,{signal:ctrl.signal}).then(
      data=>{
        if(ctrl.signal.aborted||version.current!==sequence)return;
        if(!matchesDataset(data,datasetId)){
          setState({key:requestKey,data:null,error:new Error('本表建议响应与当前范围不一致，请刷新后重试。'),pending:false});
          return;
        }
        if(page>1&&(page-1)*50>=data.total){version.current+=1;setAttempt(value=>value+1);setPage(1);return;}
        setState({key:requestKey,data,error:null,pending:false});
      },
      (error:unknown)=>{if(!ctrl.signal.aborted&&version.current===sequence)setState({key:requestKey,data:null,error,pending:false});},
    );
    return ()=>{ctrl.abort();};
  },[datasetId,page,path,requestKey]);
  function refresh():void{
    version.current+=1;
    setState({key:requestKey,data:null,error:null,pending:true});
    setAttempt(value=>value+1);
  }
  function changePage(value:number):void{
    if(value===page)return;
    version.current+=1;
    setAttempt(attemptValue=>attemptValue+1);
    setPage(value);
  }
  const current=state.key===requestKey;
  const data=current?state.data:null;
  const waiting=!current||state.pending;
  const failure=current?state.error:null;
  const reviewBusy=waiting||failure!==null||data===null;
  return <Space direction="vertical" style={{width:'100%'}}>
    <Link to={'/datasets/'+encodeURIComponent(datasetId)}>返回数据集详情</Link>
    <Typography.Title level={2}>本表编目建议</Typography.Title>
    {me.ai.provider==='fake'&&<Alert type="info" message="规则测试桩与确定性规则生成的候选，仍需人工复核。"/>}
    <Space><Button loading={waiting} disabled={waiting} onClick={refresh}>刷新建议</Button><Typography.Text type="secondary">仅显示当前数据集的待处理建议；每次刷新后重新确认。</Typography.Text></Space>
    {failure!==null&&<RequestError error={failure} retry={refresh}/>}
    {waiting&&<Loading busy><span/></Loading>}
    <Card title={'本表待确认建议'+(data?' · '+data.total:'')}>
      <DatasetSuggestionReview datasetId={datasetId} items={data?.items??[]} busy={reviewBusy} page={page} onRefresh={refresh}/>
      {data&&<Pagination current={page} total={data.total} pageSize={50} showSizeChanger={false} hideOnSinglePage disabled={reviewBusy} onChange={changePage}/>}
    </Card>
  </Space>;
}

export function Suggestions():ReactElement{
  const [params]=useSearchParams();
  const {me}=useSession();
  const values=params.getAll('dataset_id');
  if(values.length===0)return <GlobalSuggestions/>;
  const value=values[0];
  if(values.length!==1||value===undefined||!DATASET_ID.test(value)){
    return <Space direction="vertical" style={{width:'100%'}}><Typography.Title level={2}>本表编目建议</Typography.Title><Alert type="warning" message="本表范围无效" description="请从数据集详情重新打开建议；无效或重复的数据集参数不会查询全部建议。"/><Link to="/catalog">返回数据目录</Link></Space>;
  }
  const datasetId=value.toLowerCase();
  return <ScopedSuggestions key={JSON.stringify([me.tenant.id,me.user.id,datasetId])} datasetId={datasetId}/>;
}
