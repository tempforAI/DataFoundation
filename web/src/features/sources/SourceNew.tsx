import { Alert, Button, Card, Col, Form, Input, InputNumber, Row, Select, Space, Typography } from 'antd';
import { useCallback, useState } from 'react';
import type { ReactElement } from 'react';
import { useNavigate } from 'react-router';
import { request } from '../../api/client';
import { useSession, useUnsaved } from '../../app/session';
import { RequestError } from '../../shared/RequestState';
import type { Source, SourceInput, TestResult } from './types';
import { ApiDraftImport } from './ApiDraftImport';

type Kind = 'postgresql' | 'http_api' | 'file';

const RESERVED_SOURCE_KEYS = new Set([
  'raw', 'dwd', 'dws', 'ads', 'zens', 'result', 'lake', 'main', 'temp', 'system',
  'memory', 'information_schema', 'pg_catalog', 'df',
]);

function sourceKeyError(value: string): string {
  if (value.startsWith('src_') || value.startsWith('_df')) return '源键不得以 src_ 或 _df 开头；当前不能提交。';
  if (!/^[a-z][a-z0-9_]{1,31}$/.test(value)) return '源键须以小写字母开头，由 2–32 个小写字母、数字或下划线组成；当前不能提交。';
  if (RESERVED_SOURCE_KEYS.has(value)) return '此源键为保留字，请换一个源键；当前不能提交。';
  return '';
}

export function SourceNew(): ReactElement {
  const { me } = useSession();
  const nav = useNavigate();
  const [kind, setKind] = useState<Kind>('postgresql');
  const [name, setName] = useState('');
  const [key, setKey] = useState('');
  const [keyEdited, setKeyEdited] = useState(false);
  const [description, setDescription] = useState('');
  const [host, setHost] = useState('');
  const [port, setPort] = useState<number | null>(5432);
  const [database, setDatabase] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [schemas, setSchemas] = useState('public');
  const [ssl, setSsl] = useState(me.deployment.mode === 'saas' ? 'require' : 'prefer');
  const [spec, setSpec] = useState('');
  const [credentialSlot, setCredentialSlot] = useState('');
  const [apiCredential, setApiCredential] = useState('');
  const [test, setTest] = useState<TestResult | null>(null);
  const [busy, setBusy] = useState<'test'|'save'|null>(null);
  const [error, setError] = useState<unknown>(null);
  const [validation, setValidation] = useState('');
  const keyError = keyEdited ? sourceKeyError(key) : '';
  const dirty = Boolean(name || key || description || host || database || username || password || spec || apiCredential);
  const draft = useCallback(() => dirty ? { editor: 'form' as const } : null,[dirty]);
  useUnsaved(draft);

  function changed(): void { setTest(null); setValidation(''); setError(null); }

  function input(): SourceInput {
    const keyProblem = sourceKeyError(key);
    if (keyProblem) throw new Error(keyProblem);
    if (!name.trim() || name !== name.trim()) throw new Error('请填写合法的源键与名称。');
    let config: Record<string,unknown> = {};
    const credentials: Record<string,string> = {};
    if (kind === 'postgresql') {
      if (!host || !port || !database || !username || !password) throw new Error('请完整填写数据库连接和凭证。');
      config = { host, port, database, username, schemas:schemas.split(',').map((v)=>v.trim()).filter(Boolean), sslmode:ssl };
      credentials.password = password;
    } else if (kind === 'http_api') {
      const parsed: unknown = JSON.parse(spec);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('请填写 JSON 对象接口规格。');
      config = parsed as Record<string,unknown>;
      if (credentialSlot || apiCredential) {
        if (!credentialSlot || !apiCredential) throw new Error('请同时填写凭证槽名称和值。');
        credentials[credentialSlot] = apiCredential;
      }
    } else if (!me.deployment.worker) throw new Error('上传文件需要部署 df-worker。');
    return { key,name,description,type:kind,config,credentials,allow_actions:false,query_timeout_seconds:30 };
  }
  async function submit(action:'test'|'save'): Promise<void> {
    if (busy) return;
    setError(null); setValidation('');
    let body: SourceInput;
    try { body=input(); } catch (err) { setValidation(err instanceof SyntaxError ? '接口规格不是合法 JSON。' : err instanceof Error ? err.message : '请检查字段。'); return; }
    setBusy(action);
    try {
      if(action==='test') setTest(await request<TestResult>('POST','/sources/test',{body}));
      else {
        const saved = await request<Source>('POST','/sources',{body});
        setPassword(''); setApiCredential('');
        let tested: TestResult | null = null;
        if (kind !== 'file') {
          try { tested=await request<TestResult>('POST','/sources/'+encodeURIComponent(saved.id)+'/test',{body:{}}); }
          catch { /* Saved draft remains real and can be tested later at detail. */ }
        }
        void nav('/sources/'+encodeURIComponent(saved.id), { replace:true,state:{saved:true, tested} });
      }
    } catch (err) { setError(err); }
    finally { setBusy(null); }
  }
  return <Space direction="vertical" size={16} style={{ width:'100%' }}>
    <Typography.Title level={2}>新建数据源</Typography.Title>
    <Typography.Text type="secondary">选择类型 → 填写配置 → 测试 → 保存草稿 → 测已存配置 → 启用。凭证只写不读。</Typography.Text>
    <Card title="连接配置">
      <Form layout="vertical" disabled={busy!==null}>
        <Form.Item label="数据源类型" required><Select value={kind} onChange={(value:Kind)=>{setKind(value);setPassword('');setApiCredential('');changed();}}
          options={[{value:'postgresql',label:'PostgreSQL'},{value:'mysql',label:'MySQL（当前未验收启用）',disabled:true},{value:'sqlserver',label:'SQL Server（当前未验收启用）',disabled:true},{value:'http_api',label:'HTTP 接口'},{value:'file',label:me.deployment.worker?'文件':'文件（需要 df-worker）',disabled:!me.deployment.worker}]} /></Form.Item>
        <Row gutter={16}><Col xs={24} md={12}><Form.Item label="名称" required><Input aria-label="名称" value={name} maxLength={50} onChange={e=>{setName(e.target.value);changed();}} /></Form.Item></Col>
        <Col xs={24} md={12}>
          <Form.Item label="源键" required
            extra={<span id="source-key-rules">小写字母开头，2–32 个字母、数字或下划线，保存后不可直接修改；不得使用保留字或以 src_、_df 开头。重名等最终校验由服务器执行。</span>}
            {...(keyError ? { validateStatus: 'error' as const } : {})}
            help={keyError ? <span id="source-key-feedback" role="status">{keyError}</span> : undefined}>
            <Input aria-label="源键" aria-invalid={Boolean(keyError)} aria-describedby={keyError ? 'source-key-rules source-key-feedback' : 'source-key-rules'} value={key} maxLength={32} onChange={e=>{setKey(e.target.value);setKeyEdited(true);changed();}} />
          </Form.Item>
        </Col></Row>
        <Form.Item label="说明"><Input.TextArea value={description} maxLength={500} onChange={e=>setDescription(e.target.value)}/></Form.Item>
        {kind==='postgresql' && <>
          <Row gutter={16}><Col xs={24} md={16}><Form.Item label="主机" required><Input aria-label="主机" value={host} onChange={e=>{setHost(e.target.value);changed();}} placeholder="数据库主机名"/></Form.Item></Col>
            <Col xs={24} md={8}><Form.Item label="端口" required><InputNumber value={port} min={1} max={65535} onChange={n=>{setPort(n);changed();}} style={{width:'100%'}}/></Form.Item></Col></Row>
          <Row gutter={16}><Col xs={24} md={12}><Form.Item label="数据库" required><Input aria-label="数据库" value={database} onChange={e=>{setDatabase(e.target.value);changed();}}/></Form.Item></Col>
            <Col xs={24} md={12}><Form.Item label="模式" extra="逗号分隔，如 public,sales"><Input value={schemas} onChange={e=>{setSchemas(e.target.value);changed();}}/></Form.Item></Col></Row>
          <Row gutter={16}><Col xs={24} md={12}><Form.Item label="只读账号" required><Input aria-label="只读账号" value={username} autoComplete="off" onChange={e=>{setUsername(e.target.value);changed();}}/></Form.Item></Col>
            <Col xs={24} md={12}><Form.Item label="密码" required extra="不会回读或保存在浏览器存储中"><Input.Password aria-label="密码" value={password} autoComplete="new-password" onChange={e=>{setPassword(e.target.value);changed();}}/></Form.Item></Col></Row>
          <Form.Item label="TLS 模式" required><Select value={ssl} onChange={v=>{setSsl(v);changed();}} options={['require','prefer','disable'].filter(v=>me.deployment.mode!=='saas'||v==='require').map(value=>({value,label:value}))}/></Form.Item>
          <Alert type="info" message="推荐为整个连接单独创建最小权限只读账号，仅授予需要的表。服务端会执行连接地址和当前配置校验。"/>
        </>}
        {kind==='http_api' && <>
          <ApiDraftImport disabled={busy!==null} onApply={(content,slot)=>{setSpec(JSON.stringify(content,null,2));setCredentialSlot(slot);setApiCredential('');changed();}}/>

          <Form.Item label="接口规格 JSON" required extra="只填写接口声明、用户确认的地址及凭证槽引用，不在规格中粘贴令牌或密码。">
            <Input.TextArea aria-label="接口规格 JSON" value={spec} spellCheck={false} autoSize={{minRows:8,maxRows:18}} onChange={e=>{setSpec(e.target.value);changed();}} />
          </Form.Item>
          <Row gutter={16}><Col xs={24} md={12}><Form.Item label="凭证槽名称"><Input aria-label="凭证槽名称" value={credentialSlot} onChange={e=>{setCredentialSlot(e.target.value);changed();}}/></Form.Item></Col><Col xs={24} md={12}><Form.Item label="凭证值"><Input.Password aria-label="凭证值" value={apiCredential} autoComplete="new-password" onChange={e=>{setApiCredential(e.target.value);changed();}}/></Form.Item></Col></Row>
        </>}
        {kind==='file' && <Alert type="info" message="保存文件草稿后，在详情页上传 CSV（≤100 MiB）或 XLSX（≤20 MiB），由真实后台任务解析。"/>}
      </Form>
      {validation && <Alert type="error" message={validation}/>}
      {error!==null && <RequestError error={error}/>}
      {test && <Alert type={test.ok?'success':'warning'} message={test.ok?'草稿测试通过':'草稿测试未通过'} description={test.message+' · '+test.latency_ms+' ms'}/>}
      <Space style={{marginTop:16}}>
        {kind!=='file' && <Button loading={busy==='test'} disabled={busy!==null} onClick={()=>{void submit('test');}}>测试草稿</Button>}
        <Button type="primary" loading={busy==='save'} disabled={busy!==null} onClick={()=>{void submit('save');}}>{test&&!test.ok?'仍然保存为草稿':'保存为草稿'}</Button>
      </Space>
    </Card>
  </Space>;
}
