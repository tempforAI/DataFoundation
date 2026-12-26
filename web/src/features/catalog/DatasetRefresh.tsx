import { Alert, Button, Checkbox, Modal, Space, Typography } from 'antd';
import { useState } from 'react';
import type { ReactElement } from 'react';
import { request } from '../../api/client';
import type { components,paths } from '../../api/schema';
import { RequestError } from '../../shared/RequestState';

type Dataset=paths['/api/v1/datasets/{id}']['get']['responses'][200]['content']['application/json'];
type Refresh=components['schemas']['DirectRefreshOut'];
type State={basis:Dataset;candidates:string[];selected:string[];review:boolean};
export function DatasetRefresh({dataset,manages,onChanged}:{dataset:Dataset;manages:boolean;onChanged:()=>void}):ReactElement|null {
  const [state,setState]=useState<State|null>(null);
  const [busy,setBusy]=useState(false);const [error,setError]=useState<unknown>(null);const [message,setMessage]=useState('');
  const direct=dataset.kind==='federated'&&dataset.origin==='table'&&typeof dataset.policy_version==='number'&&typeof dataset.source_config_version==='number';
  const api=dataset.kind==='api';
  if(!manages||(!direct&&!api))return null;
  async function refresh():Promise<void>{
    if(!state||busy||!manages||state.basis.id!==dataset.id)return;
    const basis=state.basis;
    setBusy(true);setError(null);
    try{
      const path='/datasets/'+encodeURIComponent(basis.id)+'/refresh';
      if(basis.kind==='api'){
        await request('POST',path);setState(null);setMessage('已刷新接口字段，请核对新分类。');
      }else{
        if(typeof basis.policy_version!=='number'||typeof basis.source_config_version!=='number')return;
        const out=await request<Refresh>('POST',path,{body:{if_updated_at:basis.updated_at,policy_version:basis.policy_version,source_config_version:basis.source_config_version,confirm_new_columns:state.selected}});
        if(out.reviewable_new_columns?.length){
          setState({basis:out,candidates:out.reviewable_new_columns,selected:[],review:true});
          setMessage('结构已核对；仍有新字段待明确选择。');
        }else{
          setState(null);setMessage(out.refresh_pending?'结构仍有待审核事项，请联系数据集管理员。':'已按当前完整发现刷新结构，请核对待确认字段。');
        }
      }
      onChanged();
    }catch(err){setError(err);}finally{setBusy(false);}
  }
  return <Space direction="vertical">
    <Button disabled={busy} onClick={()=>{setError(null);setState({basis:dataset,candidates:[],selected:[],review:false});}}>刷新字段结构</Button>
    {message&&<Alert type="info" showIcon message={message}/>}
    <Modal title={state?.review?'选择要登记的新字段':'确认刷新字段结构'} open={state!==null}
      onCancel={()=>{if(!busy)setState(null);}} onOk={()=>{void refresh();}} confirmLoading={busy}
      okText={state?.review?'登记选中字段':'核对结构'} cancelText="返回" okButtonProps={{disabled:Boolean(state?.review&&!state.selected.length)}}>
      <Space direction="vertical" style={{width:'100%'}}>
        <Typography.Paragraph>{api?'根据当前接口字段配置刷新，服务端会重新验证权限及来源。':'以当前完整发现、数据集版本与实体身份审核结构。不自动恢复已删除字段或继承旧字段权限，也不将新字段自动授权。'}</Typography.Paragraph>
        {state?.review&&<>
          <Typography.Paragraph>选中的新字段登记后仍待敏感级确认；不选择不会添加。</Typography.Paragraph>
          <Checkbox.Group value={state.selected} onChange={values=>setState({...state,selected:values.filter((x):x is string=>typeof x==='string')})}>
            <Space direction="vertical">{state.candidates.map(name=><Checkbox key={name} value={name}>{name}</Checkbox>)}</Space>
          </Checkbox.Group>
        </>}
        {error!==null&&<RequestError error={error}/>}
      </Space>
    </Modal>
  </Space>;
}
