import { Alert, Button, Card, Radio, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { Link } from 'react-router';
import type { components, paths } from '../../api/schema';
import { Loading, RequestError } from '../../shared/RequestState';
import { useRequest } from '../../shared/useRequest';

type Graph=paths['/api/v1/lineage/graph']['get']['responses'][200]['content']['application/json'];
type Node=components['schemas']['GraphNode'];
type Direction='up'|'down'|'both';

function nodeLabel(node:Node,root:string,sourceLink:boolean):ReactElement {
  const label=node.label||node.name;
  if(node.type==='dataset'&&node.id!==root)return <Link to={'/datasets/'+encodeURIComponent(node.id)}>{label}</Link>;
  if(node.type==='source'&&sourceLink)return <Link to={'/sources/'+encodeURIComponent(node.id)}>{label}</Link>;
  return <Typography.Text>{label}</Typography.Text>;
}

function GraphResult({dataset,direction,sourceLink,onRefresh}:{dataset:string;direction:Direction;sourceLink:boolean;onRefresh:()=>void}):ReactElement {
  const query=new URLSearchParams({node:'dataset:'+dataset,direction,depth:'2'});
  const result=useRequest<Graph>('/lineage/graph?'+query.toString());
  const data=result.data;
  const nodes=new Map(data?.nodes.map(n=>[n.type+':'+n.id,n])??[]);
  // Render only the currently returned, visible endpoints. Never render a raw
  // edge key for an absent node or fetch its metadata independently.
  const visibleEdges=data?.edges.flatMap(edge=>{
    const from=nodes.get(edge.from),to=nodes.get(edge.to);
    return from&&to?[{from,to,via:edge.via.type}]:[];
  })??[];
  return <Loading busy={result.busy}>
    {result.error!==null?<RequestError error={result.error} retry={onRefresh}/>:data!==null&&<Space direction="vertical" style={{width:'100%'}}>
      {data.truncated&&<Alert type="warning" showIcon message="血缘图达到显示上限，仅展示部分已登记边。"/>}
      {data.hidden_count>0&&<Alert type="info" showIcon message={`另有 ${data.hidden_count} 个节点当前不可见。`}/>}
      {visibleEdges.length===0?<Typography.Text type="secondary">当前没有可见的已登记表级血缘边。</Typography.Text>:<ul>
        {visibleEdges.map((edge,index)=><li key={edge.from.type+edge.from.id+':'+edge.to.type+edge.to.id+':'+edge.via+index}>
          <Space>{nodeLabel(edge.from,dataset,sourceLink)}<Typography.Text type="secondary">{edge.via==='upload'?'上传':'登记'} →</Typography.Text>{nodeLabel(edge.to,dataset,sourceLink)}</Space>
        </li>)}
      </ul>}
      <Button size="small" onClick={onRefresh}>重新检查血缘</Button>
    </Space>}
  </Loading>;
}

export function DatasetLineage({dataset,sourceLink}:{dataset:string;sourceLink:boolean}):ReactElement {
  const [open,setOpen]=useState(false);
  const [direction,setDirection]=useState<Direction>('up');
  const [revision,setRevision]=useState(0);
  return <Card size="small" title="表级血缘" extra={<Button type="link" onClick={()=>setOpen(value=>!value)}>{open?'收起血缘':'查看表级血缘'}</Button>}>
    <Typography.Paragraph type="secondary">只显示已登记且当前有发现权限的直接数据源与数据集关系。尚未证明的关系不会推断展示。</Typography.Paragraph>
    {open&&<Space direction="vertical" style={{width:'100%'}}>
      <Radio.Group aria-label="血缘方向" value={direction} onChange={event=>{const next:unknown=event.target.value;if(next==='up'||next==='down'||next==='both')setDirection(next);}}>
        <Radio.Button value="up">上游</Radio.Button><Radio.Button value="down">下游</Radio.Button><Radio.Button value="both">双向</Radio.Button>
      </Radio.Group>
      <GraphResult key={dataset+':'+direction+':'+revision} dataset={dataset} direction={direction} sourceLink={sourceLink} onRefresh={()=>setRevision(value=>value+1)}/>
    </Space>}
  </Card>;
}
