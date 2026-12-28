import { Button, Empty, Input, Select, Space, Table, Tag, Typography } from 'antd';
import type { ReactElement } from 'react';
import { Link, useSearchParams } from 'react-router';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';

type Dataset = components['schemas']['DatasetRead'];
type DatasetList = components['schemas']['DatasetList'];
const KINDS:Record<string,string>={federated:'直连',lake:'留存或文件快照',api:'HTTP 接口'};
function descriptionPreview(value:string):string{
  const chars=Array.from(value);
  return chars.length>80?chars.slice(0,80).join('')+'…':value||'—';
}
function freshnessDetails(dataset:Dataset,timezone:string):ReactElement{
  const loaded=dataset.freshness.last_loaded_at;
  return <Space direction="vertical" size="small">
    {dataset.kind==='lake'&&<Typography.Text {...(loaded===null?{}:{title:businessTime(loaded,timezone,true)+'（业务时区 '+timezone+'）'})}>
      {loaded===null?'最近写入：未提供时间':'最近写入：'+businessTime(loaded,timezone)}
    </Typography.Text>}
    {dataset.freshness.stale&&<Tag color="orange">数据状态过旧</Tag>}
    {dataset.schema_drift!==null&&<Tag color="red">结构已变化</Tag>}
    {dataset.kind!=='lake'&&!dataset.freshness.stale&&dataset.schema_drift===null&&<Typography.Text type="secondary">—</Typography.Text>}
  </Space>;
}
export function Catalog():ReactElement{
  const {me}=useSession();
  const [params,setParams]=useSearchParams();
  const q=params.get('q')??'',kind=params.get('kind')??'';
  const sort=params.get('sort')==='-updated_at'?'-updated_at':'full_name';
  const limit=[20,50,100].includes(Number(params.get('limit')))?Number(params.get('limit')):20;
  const offset=Math.max(0,Number(params.get('offset'))||0);
  const query=new URLSearchParams({limit:String(limit),offset:String(offset)});
  if(q)query.set('q',q);if(kind)query.set('kind',kind);
  if(sort!=='full_name')query.set('sort',sort);
  const result=useRequest<DatasetList>('/datasets?'+query.toString());
  function filter(k:string,v:string):void{const next=new URLSearchParams(params);if(v)next.set(k,v);else next.delete(k); next.delete('offset');setParams(next);}
  return <Space direction="vertical" size={16} style={{width:'100%'}}>
    <Space style={{justifyContent:'space-between',width:'100%'}}><Typography.Title level={2} style={{margin:0}}>数据目录</Typography.Title>
      {me.features.includes('df.dataset.manage')&&<Link to="/catalog/suggestions"><Button>编目建议</Button></Link>}</Space>
    <Typography.Paragraph type="secondary">只列当前有权发现的数据集；隐藏字段和无权数据集不出现。</Typography.Paragraph>
    <Space><Input.Search key={q} defaultValue={q} aria-label="搜索数据集" placeholder="名称、标签或说明" onSearch={v=>filter('q',v)} allowClear/>
      <Select aria-label="数据集类型" value={kind} onChange={v=>filter('kind',v)} style={{width:180}} options={[{value:'',label:'全部类型'},...Object.entries(KINDS).map(([value,label])=>({value,label}))]}/>
      <Select aria-label="数据集排序" value={sort} onChange={v=>filter('sort',v==='full_name'?'':v)} style={{width:170}} options={[{value:'full_name',label:'逻辑名升序'},{value:'-updated_at',label:'最近更新'}]}/></Space>
    {result.error!==null&&<RequestError error={result.error} retry={result.retry}/>}
    <Table<Dataset> dataSource={result.data?.items??[]} loading={result.busy} rowKey="id" locale={{emptyText:<Empty description={q||kind?'没有符合条件的数据集':'还没有可访问的数据集'}/>}}
      pagination={{current:Math.floor(offset/limit)+1,pageSize:limit,total:result.data?.total??0,showSizeChanger:true,pageSizeOptions:[20,50,100],onChange:(page,size)=>{const next=new URLSearchParams(params);next.set('limit',String(size));next.set('offset',String((page-1)*size));setParams(next);}}}
      columns={[
        {title:'逻辑名',key:'name',render:(_,d)=><Link to={'/datasets/'+encodeURIComponent(d.id)}>{d.full_name}<br/><Typography.Text type="secondary">{d.label}</Typography.Text></Link>},
        {title:'类型',key:'kind',render:(_,d)=><Space>{KINDS[d.kind]??d.kind}{d.api_only&&<Tag>仅接口读取</Tag>}</Space>},
        {title:'说明',key:'description',render:(_,d)=><Typography.Text>{descriptionPreview(d.description)}</Typography.Text>},
        {title:'新鲜度与结构',key:'freshness',render:(_,d)=>freshnessDetails(d,me.timezone)},
        {title:'我的权限',key:'actions',render:(_,d)=><Space wrap>{d.my_actions.map(a=><Tag key={a}>{a}</Tag>)}</Space>},
        {title:'更新',key:'updated',render:(_,d)=>businessTime(d.updated_at,me.timezone)},
      ]}/>
  </Space>;
}
