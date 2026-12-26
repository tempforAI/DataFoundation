import { Alert, Button, Modal, Result, Skeleton, Space } from 'antd';
import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { ApiError, request, setActivityHandler, setUnauthorizedHandler, signOut } from '../api/client';
import { errorMessage } from '../api/errors';
import type { components } from '../api/schema';
import { cleanTarget, nextLogin } from './sessionUrl';
import { saveDraft } from '../shared/draftStore';
import type { DraftEditor } from '../shared/draftStore';

export type Me = components['schemas']['Me'];
export type Unsaved = { editor: DraftEditor; text: string } | { editor: 'form'; text?: string };
type SessionValue = {
  me: Me;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
  registerUnsaved: (get: () => Unsaved | null) => () => void;
};
const Session = createContext<SessionValue | null>(null);

export function useSession(): SessionValue {
  const value = useContext(Session);
  if (!value) throw new Error('缺少会话上下文');
  return value;
}

export function SessionProvider({ children }: { children: ReactNode }): ReactElement {
  const [me, setMe] = useState<Me | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [loop, setLoop] = useState(false);
  const [idle, setIdle] = useState(false);
  const [absolute, setAbsolute] = useState(false);
  const [pending, setPending] = useState<{ target: string; draft: Unsaved; tenant: string; user: string } | null>(null);
  const [draftError, setDraftError] = useState(false);
  const currentIdentity = useRef<{ tenant: string; user: string } | null>(null);
  const dirty = useRef<(() => Unsaved | null) | null>(null);
  const registerUnsaved = useCallback((get: () => Unsaved | null) => {
    dirty.current = get;
    return () => { if (dirty.current === get) dirty.current = null; };
  }, []);
  const last = useRef(0);
  const redirecting = useRef(false);
  const applyMe = useCallback((value: Me) => {
    currentIdentity.current = { tenant: value.tenant.id, user: value.user.id };
    setMe(value);
    setFailure(null);
    last.current = Date.now();
    setIdle(false);
    const current = window.location.pathname + window.location.search;
    const clean = cleanTarget(window.location.pathname, window.location.search);
    if (clean !== current) window.history.replaceState(window.history.state, '', clean);
  }, []);
  const applyError = useCallback((error: unknown) => {
    if (!(error instanceof ApiError && error.status === 401)) setFailure(error);
  }, []);
  const refresh = useCallback(() => request<Me>('GET', '/me').then(applyMe, applyError), [applyMe, applyError]);
  const logout = useCallback(async () => {
    await signOut();
    window.location.assign('/sso/logged-out');
  }, []);

  useEffect(() => {
    const onUnauthorized = (error: ApiError) => {
      if (redirecting.current) return;
      redirecting.current = true;
      const draft = dirty.current?.();
      const identity = currentIdentity.current;
      setMe(null);
      const target = nextLogin(window.location.pathname, window.location.search, Date.now());
      if (target === null) { setLoop(true); setFailure(error); }
      else if (draft && identity) setPending({ target, draft, ...identity });
      else window.location.assign(target);
    };
    const activity = () => { last.current = Date.now(); setIdle(false); };
    setUnauthorizedHandler(onUnauthorized);
    setActivityHandler(activity);
    window.addEventListener('keydown', activity);
    window.addEventListener('pointerdown', activity);
    const ctrl = new AbortController();
    void request<Me>('GET', '/me', { signal: ctrl.signal }).then(
      (value) => { if (!ctrl.signal.aborted) applyMe(value); },
      (error: unknown) => { if (!ctrl.signal.aborted) applyError(error); },
    );
    return () => {
      ctrl.abort();
      setUnauthorizedHandler(null);
      setActivityHandler(null);
      window.removeEventListener('keydown', activity);
      window.removeEventListener('pointerdown', activity);
    };
  }, [applyMe, applyError]);

  useEffect(() => {
    if (!me) return;
    const tick = () => {
      const now = Date.now();
      setIdle(now - last.current >= Math.max(0, me.session.idle_timeout_seconds - 300) * 1000);
      setAbsolute(Date.parse(me.session.expires_at) - now <= 600_000);
    };
    tick();
    const timer = window.setInterval(tick, 15_000);
    return () => window.clearInterval(timer);
  }, [me]);

  if (pending) return <Modal open closable={false} maskClosable={false} keyboard={false} title="登录已失效"
    footer={<Space>
      {pending.draft.text && <Button onClick={() => { void navigator.clipboard.writeText(pending.draft.text ?? '').catch(() => setDraftError(true)); }}>复制未保存内容</Button>}
      <Button type="primary" onClick={() => {
        if (pending.draft.editor !== 'form') {
          try { saveDraft(pending.tenant, pending.user, pending.draft.editor, pending.draft.text); }
          catch { setDraftError(true); return; }
        }
        window.location.assign(pending.target);
      }}>重新登录</Button>
      {draftError && <Button danger onClick={() => window.location.assign(pending.target)}>不保存并重新登录</Button>}
    </Space>}>
    <TypographyBody draft={pending.draft} />
    {draftError && <Alert type="warning" message="未能保存或复制草稿。请手动复制，或明确选择不保存。" />}
  </Modal>;
  if (loop) return <Result status="error" title="无法建立登录会话" subTitle={failure instanceof ApiError ? failure.requestId ?? undefined : undefined}
    extra={<Button href="/sso/login?target=%2Fapp%2F">重新进入</Button>} />;
  if (!me && failure) return <Result status="warning" title={errorMessage(failure)}
    extra={<Button onClick={() => { void refresh(); }}>重试</Button>} />;
  if (!me) return <div style={{ margin: 32 }}><Skeleton active paragraph={{ rows: 5 }} /></div>;
  return <Session.Provider value={{ me, refresh, logout, registerUnsaved }}>
    <Space direction="vertical" style={{ width: '100%' }}>
      {idle && <Alert type="warning" showIcon message="长时间未操作，即将退出"
        action={<Button size="small" onClick={() => { void refresh(); }}>继续使用</Button>} />}
      {absolute && <Alert type="info" showIcon message="本次登录即将到期，请保存正在编辑的内容。" />}
      {children}
    </Space>
  </Session.Provider>;
}

function TypographyBody({ draft }: { draft: Unsaved }): ReactElement {
  return <p>重新登录后会回到本页。{draft.editor === 'form' ? '其他未保存的表单内容将丢失。' : 'SQL 与 YAML 文本会在本标签页临时保存，登录后恢复。'}</p>;
}

/** The editor supplies only its own unsaved text; never credential values or query results. */
export function useUnsaved(get: () => Unsaved | null): void {
  const { registerUnsaved } = useSession();
  useEffect(() => {
    const unregister = registerUnsaved(get);
    const beforeUnload = (event: BeforeUnloadEvent) => {
      if (get() !== null) { event.preventDefault(); event.returnValue = ''; }
    };
    window.addEventListener('beforeunload', beforeUnload);
    return () => { unregister(); window.removeEventListener('beforeunload', beforeUnload); };
  }, [get, registerUnsaved]);
}
