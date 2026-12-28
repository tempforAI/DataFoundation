import { CloseCircleFilled } from '@ant-design/icons';
import { Input, Typography } from 'antd';
import type { InputRef } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { KeyboardEvent, ReactElement } from 'react';
import { Link, useNavigate } from 'react-router';
import { request } from '../api/client';
import type { components } from '../api/schema';

type SearchOut=components['schemas']['SearchOut'];
type SearchItem=components['schemas']['SearchItem'];
type Preview={query:string;state:'loading'|'ready'|'error';items:SearchItem[]};
const RESULTS_ID='topbar-dataset-results';

/** The shell mounts this only for df.catalog.view, keyed by current tenant/user. */
export function TopbarDatasetSearch():ReactElement {
  const navigate=useNavigate();
  const [input,setInput]=useState('');
  const [open,setOpen]=useState(false);
  const [preview,setPreview]=useState<Preview|null>(null);
  const current=useRef('');
  const active=useRef<AbortController|null>(null);
  const inputRef=useRef<InputRef>(null);
  const resultRef=useRef<HTMLUListElement>(null);
  const query=input.trim();
  const tooLong=query!==''&&Array.from(input).length>200;
  const shown=open&&query!==''&&!tooLong&&preview?.query===query?preview:null;

  useEffect(()=>{
    const word=input.trim();
    if(!open||word===''||Array.from(input).length>200)return;
    const ctrl=new AbortController();
    active.current=ctrl;
    const timer=window.setTimeout(()=>{
      if(ctrl.signal.aborted||current.current!==word)return;
      setPreview({query:word,state:'loading',items:[]});
      const params=new URLSearchParams({q:word,kinds:'dataset',limit:'5'});
      void request<SearchOut>('GET','/catalog/search?'+params.toString(),{signal:ctrl.signal}).then(
        data=>{if(!ctrl.signal.aborted&&current.current===word)setPreview({query:word,state:'ready',items:data.items.filter(item=>item.kind==='dataset').slice(0,5)});},
        ()=>{if(!ctrl.signal.aborted&&current.current===word)setPreview({query:word,state:'error',items:[]});},
      );
    },250);
    return ()=>{
      window.clearTimeout(timer);
      ctrl.abort();
      if(active.current===ctrl)active.current=null;
    };
  },[input,open]);

  function change(value:string):void {
    active.current?.abort();
    current.current=value.trim();
    setInput(value);
    setPreview(null);
    setOpen(true);
  }
  function close():void {
    active.current?.abort();
    setOpen(false);
    setPreview(null);
  }
  function dismiss():void {
    inputRef.current?.focus();
    close();
  }
  function search(value:string):void {
    const word=value.trim();
    if(word!==''&&Array.from(value).length>200)return;
    close();
    void navigate(word===''?'/catalog':'/catalog?q='+encodeURIComponent(value));
  }
  function resultKeys(event:KeyboardEvent<HTMLUListElement>):void {
    if(event.key==='Escape'){event.preventDefault();dismiss();return;}
    if(event.key!=='ArrowDown'&&event.key!=='ArrowUp')return;
    const links=Array.from(event.currentTarget.querySelectorAll<HTMLAnchorElement>('a'));
    if(links.length===0)return;
    const index=links.findIndex(link=>link===document.activeElement);
    const next=event.key==='ArrowDown'?(index+1)%links.length:(index+links.length-1)%links.length;
    event.preventDefault();
    links[next]?.focus();
  }
  return <div role="search" aria-label="数据集全局搜索" style={{position:'relative',width:180,lineHeight:'normal'}}
    onBlur={event=>{if(!event.currentTarget.contains(event.relatedTarget))close();}}>
    <Input.Search ref={inputRef} aria-label="全局搜索" placeholder="搜索数据集" value={input}
      allowClear={{clearIcon:<span role="img" aria-label="清除全局搜索"><CloseCircleFilled aria-hidden="true"/></span>}}
      aria-controls={shown!==null?RESULTS_ID:undefined} aria-expanded={shown!==null}
      aria-describedby={open&&tooLong?'topbar-search-limit':undefined}
      onChange={event=>change(event.target.value)} onFocus={()=>setOpen(true)} onClick={()=>setOpen(true)}
      onSearch={(value,_event,info)=>{if(info?.source!=='clear')search(value);}}
      onKeyDown={event=>{
        if(event.key==='Escape'){event.preventDefault();dismiss();}
        if(event.key==='ArrowDown'&&!open&&query!==''&&!tooLong){event.preventDefault();setOpen(true);return;}
        if(event.key==='ArrowDown'&&shown?.state==='ready'&&shown.items.length>0){
          event.preventDefault();resultRef.current?.querySelector<HTMLAnchorElement>('a')?.focus();
        }
      }}/>
    {open&&tooLong&&<Typography.Text id="topbar-search-limit" type="warning" role="status">关键词最多200字</Typography.Text>}
    {shown!==null&&<div id={RESULTS_ID} style={{position:'absolute',top:'100%',right:0,width:340,maxHeight:360,overflowY:'auto',zIndex:20,background:'#fff',border:'1px solid #d9d9d9',padding:12,boxShadow:'0 4px 12px #0002'}}>
      {shown.state==='loading'&&<div role="status">正在搜索数据集</div>}
      {shown.state==='error'&&<div role="status">暂时无法搜索数据集，请修改关键词后重试。</div>}
      {shown.state==='ready'&&(shown.items.length===0?<div role="status">没有匹配的可见数据集</div>:
        <ul ref={resultRef} aria-label="数据集搜索预览" style={{margin:0,paddingLeft:20}} onKeyDown={resultKeys}>
          {shown.items.map(item=><li key={item.id} style={{marginBottom:8}}>
            <Link to={'/datasets/'+encodeURIComponent(item.id)} onClick={close}>
              <strong>{item.label||item.name}</strong><br/>
              <Typography.Text type="secondary">{item.name}</Typography.Text><br/>
              <Typography.Text>{item.description||'—'}</Typography.Text>
            </Link>
          </li>)}
        </ul>)}
    </div>}
  </div>;
}
