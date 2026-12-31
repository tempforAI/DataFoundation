import { Alert, Button, Col, Empty, Input, Row, Select, Space, Table, Tag, Tooltip, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router';
import type { components } from '../../api/schema';
import { useSession } from '../../app/session';
import { businessTime } from '../../shared/format';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';
import { useSqlWorkspace } from '../sql/workspace';
import { validId } from '../tasks/workModel';

type Dataset = components['schemas']['DatasetRead'];
type DatasetList = components['schemas']['DatasetList'];
type TreeOut = components['schemas']['TreeOut'];
const KINDS:Record<string,string>={federated:'直连',lake:'留存或文件快照',api:'HTTP 接口'};
const QUALITY:Record<Dataset['quality_status'],{label:string;color:string}>={ok:{label:'正常',color:'green'},warn:{label:'告警',color:'orange'},failed:{label:'失败',color:'red'},unknown:{label:'未知',color:'default'}};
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
  const workspace=useSqlWorkspace();
  const navigate=useNavigate();
  const [draftNotice,setDraftNotice]=useState('');
  const [params,setParams]=useSearchParams();
  const q=params.get('q')??'',kind=params.get('kind')??'',space=params.get('space')??'';
  const showQuality=me.deployment.tier>=2;
  const qualityParam=params.get('quality_status')??'';
  const quality=showQuality&&Object.hasOwn(QUALITY,qualityParam)?qualityParam:'';
  const ownerValues=params.getAll('owner_id');
  const hasOwnerFilter=ownerValues.length>0;
  const invalidOwner=hasOwnerFilter&&(ownerValues.length!==1||!validId(ownerValues[0]??''));
  const owner=hasOwnerFilter&&!invalidOwner?ownerValues[0]??'':'';
  const myOwner=typeof me.user?.id==='string'&&validId(me.user.id)&&typeof me.tenant?.id==='string'&&validId(me.tenant.id)?me.user.id:null;
  const staleValues=params.getAll('stale');
  const hasStaleFilter=staleValues.length>0;
  const invalidStale=hasStaleFilter&&(staleValues.length!==1||(staleValues[0]!=='true'&&staleValues[0]!=='false'));
  const stale=hasStaleFilter&&!invalidStale?staleValues[0]??'':'';
  const sort=params.get('sort')==='-updated_at'?'-updated_at':'full_name';
  const limit=[20,50,100].includes(Number(params.get('limit')))?Number(params.get('limit')):20;
  const offset=Math.max(0,Number(params.get('offset'))||0);
  const query=new URLSearchParams({limit:String(limit),offset:String(offset)});
  if(q)query.set('q',q);if(kind)query.set('kind',kind);
  if(sort!=='full_name')query.set('sort',sort);
  if(space)query.set('space',space);
  if(quality)query.set('quality_status',quality);
  if(owner)query.set('owner_id',owner);
  if(stale)query.set('stale',stale);
  const tree=useRequest<TreeOut>('/catalog/tree?purpose=query');
  const result=useRequest<DatasetList>(invalidOwner||invalidStale?null:'/datasets?'+query.toString());
  const matchingOwner=owner?result.data?.items.find(row=>typeof row.owner?.id==='string'
    && row.owner.id.toLowerCase()===owner.toLowerCase()&&typeof row.owner.name==='string'&&row.owner.name.trim()!=='')?.owner:null;
  const ownerSummary=owner&&myOwner&&owner.toLowerCase()===myOwner.toLowerCase()?'当前筛选：由我负责'
    :matchingOwner?'当前筛选：由'+matchingOwner.name+'负责':'当前筛选：按负责人';
  function filter(k:string,v:string):void{const next=new URLSearchParams(params);if(v)next.set(k,v);else next.delete(k); next.delete('offset');setParams(next);}
  const hasFilters=Boolean(q||kind||space||quality||hasOwnerFilter||hasStaleFilter);
  const isEmptyResult=!result.busy&&result.error===null&&result.data!==null&&result.data.total===0&&result.data.items.length===0;
  const canClearFilters=hasFilters&&isEmptyResult;
  const emptyDescription=invalidOwner?'负责人筛选无效':invalidStale?'新鲜度筛选无效':result.busy?'正在读取数据集':result.error!==null?'暂时无法读取数据集':isEmptyResult?(hasFilters?'没有符合条件的数据集':'还没有可访问的数据集'):'当前页没有数据集';
  function clearFilters():void{const next=new URLSearchParams(params);for(const key of ['q','kind','space','owner_id','stale','offset',...(showQuality?['quality_status']:[])])next.delete(key);setParams(next);}
  function openSql(dataset:Dataset):void{
    if(workspace?.canOpenDataset(dataset)!==true)return;
    const opened=workspace.openDataset(dataset);
    if(opened==='opened'){setDraftNotice('');void navigate('/sql');}
    else if(opened==='full')setDraftNotice('最多可打开 10 个查询标签。');
    else setDraftNotice('无法打开该数据集的 SQL 草稿。');
  }
  return <Space direction="vertical" size={16} style={{width:'100%'}}>
    <Space style={{justifyContent:'space-between',width:'100%'}}><Typography.Title level={2} style={{margin:0}}>数据目录</Typography.Title>
      {me.features.includes('df.dataset.manage')&&<Link to="/catalog/suggestions"><Button>编目建议</Button></Link>}</Space>
    <Typography.Paragraph type="secondary">只列当前有权发现的数据集；隐藏字段和无权数据集不出现。</Typography.Paragraph>
    {draftNotice&&<Alert type="info" showIcon message={draftNotice}/>}
    <Row gutter={[16,16]} style={{width:'100%'}}>
      <Col xs={24} md={6}>
        <nav aria-label="数据目录空间">
          <Space direction="vertical" style={{width:'100%'}}>
            <Typography.Text strong>数据空间</Typography.Text>
            <Button block type={space===''?'primary':'default'} aria-pressed={space===''} onClick={()=>filter('space','')}>全部空间</Button>
            {tree.error!==null&&<RequestError error={tree.error} retry={tree.retry}/>}
            <Loading busy={tree.busy}>
              {tree.data?.spaces.length===0&&<Empty description="还没有可访问的空间"/>}
              {tree.data?.spaces.map(node=><Button block key={node.key} type={space===node.key?'primary':'default'} aria-pressed={space===node.key} onClick={()=>filter('space',node.key)}>{node.label}</Button>)}
            </Loading>
          </Space>
        </nav>
      </Col>
      <Col xs={24} md={18}>
        <Space direction="vertical" size={16} style={{width:'100%'}}>
          <Space wrap><Input.Search key={q} defaultValue={q} aria-label="搜索数据集" placeholder="名称、标签或说明" onSearch={v=>filter('q',v)} allowClear/>
            <Select aria-label="数据集类型" value={kind} onChange={v=>filter('kind',v)} style={{width:180}} options={[{value:'',label:'全部类型'},...Object.entries(KINDS).map(([value,label])=>({value,label}))]}/>
            {showQuality&&<Select aria-label="数据质量状态" value={quality} onChange={v=>filter('quality_status',v)} style={{width:170}} options={[{value:'',label:'全部质量状态'},...Object.entries(QUALITY).map(([value,state])=>({value,label:state.label}))]}/>}
            <Select aria-label="数据集新鲜度" value={invalidStale?undefined:stale} placeholder="无效新鲜度筛选" onChange={v=>{if(v===''||v==='true'||v==='false')filter('stale',v);}} style={{width:180}} options={[{value:'',label:'全部新鲜度'},{value:'true',label:'已标记过旧'},{value:'false',label:'未标记过旧'}]}/>
            {hasStaleFilter&&<Button onClick={()=>filter('stale','')}>清除新鲜度筛选</Button>}
            {myOwner!==null&&<Button aria-pressed={owner!==''&&owner.toLowerCase()===myOwner.toLowerCase()} onClick={()=>filter('owner_id',myOwner)}>只看我的</Button>}
            {hasOwnerFilter&&<Button onClick={()=>filter('owner_id','')}>清除负责人筛选</Button>}
            <Select aria-label="数据集排序" value={sort} onChange={v=>filter('sort',v==='full_name'?'':v)} style={{width:170}} options={[{value:'full_name',label:'逻辑名升序'},{value:'-updated_at',label:'最近更新'}]}/></Space>
          {invalidOwner&&<Alert type="warning" showIcon message="负责人筛选无效，请清除后重新选择。"/>}
          {invalidStale&&<Alert type="warning" showIcon message="新鲜度筛选无效，请清除后重新选择。"/>}
          {owner&&<Space wrap><Typography.Text>{ownerSummary}</Typography.Text><Typography.Text type="secondary">只显示你有权发现的数据集，不会切换查看身份。</Typography.Text></Space>}
          {result.error!==null&&<RequestError error={result.error} retry={result.retry}/>}
          <Table<Dataset> dataSource={result.data?.items??[]} loading={result.busy} rowKey="id" scroll={{x:'max-content'}} locale={{emptyText:<Empty description={emptyDescription}>{canClearFilters&&<Button onClick={clearFilters}>清除筛选</Button>}</Empty>}}
            pagination={{current:Math.floor(offset/limit)+1,pageSize:limit,total:result.data?.total??0,showSizeChanger:true,pageSizeOptions:[20,50,100],onChange:(page,size)=>{const next=new URLSearchParams(params);next.set('limit',String(size));next.set('offset',String((page-1)*size));setParams(next);}}}
            columns={[
              {title:'逻辑名',key:'name',render:(_,d)=><Link to={'/datasets/'+encodeURIComponent(d.id)}>{d.full_name}<br/><Typography.Text type="secondary">{d.label}</Typography.Text></Link>},
              {title:'类型',key:'kind',render:(_,d)=><Space>{KINDS[d.kind]??d.kind}{d.api_only&&<Tag>仅接口读取</Tag>}</Space>},
              {title:'说明',key:'description',render:(_,d)=><Typography.Text>{descriptionPreview(d.description)}</Typography.Text>},
              {title:'负责人',key:'owner',render:(_,d)=>d.owner?<Space direction="vertical" size="small"><Typography.Text>{typeof d.owner.name==='string'&&d.owner.name.trim()?d.owner.name:'未返回负责人姓名'}</Typography.Text>{typeof d.owner.id==='string'&&validId(d.owner.id)&&<Button type="link" onClick={()=>filter('owner_id',d.owner.id)}>查看此人负责的数据集</Button>}</Space>:<Typography.Text type="secondary">未返回负责人</Typography.Text>},
              {title:'新鲜度与结构',key:'freshness',render:(_,d)=>freshnessDetails(d,me.timezone)},
              ...(showQuality?[{title:'质量状态',key:'quality',render:(_:unknown,d:Dataset)=><Tag color={QUALITY[d.quality_status]?.color}>{QUALITY[d.quality_status]?.label??'—'}</Tag>}]:[]),
              {title:'我的权限',key:'actions',render:(_,d)=>{
                const actions:unknown=d.my_actions;
                if(!Array.isArray(actions)||!actions.every((action:unknown)=>typeof action==='string'))return <Typography.Text type="secondary">—</Typography.Text>;
                const discoverOnly=!result.busy&&result.error===null&&result.data!==null&&actions.length===1&&actions[0]==='discover';
                return <Space wrap>{actions.map((action:string,index:number)=><Tag key={index+':'+action}>{action}</Tag>)}{discoverOnly&&<Tooltip title="你能看到它,但没有查询权限,请联系管理员授权" trigger={['hover','focus']}><Tag tabIndex={0}>仅可见目录</Tag></Tooltip>}</Space>;
              }},
              ...(workspace!==null&&me.features.includes('df.sql.use')?[{title:'操作',key:'open_sql',render:(_:unknown,d:Dataset)=>workspace.canOpenDataset(d)?<Button onClick={()=>openSql(d)}>在 SQL 控制台打开</Button>:<Typography.Text type="secondary">—</Typography.Text>}]:[]),
              {title:'更新',key:'updated',render:(_,d)=>businessTime(d.updated_at,me.timezone)},
            ]}/>
        </Space>
      </Col>
    </Row>
  </Space>;
}
