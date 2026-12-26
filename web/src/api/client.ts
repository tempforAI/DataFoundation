// 唯一的请求入口(13 §2.7);工程守卫第 3 条:fetch 只允许出现在本文件。
// 凭证只靠同站 Cookie;改状态请求做 CSRF 双提交;错误体统一解析;请求编号随错误交给页面。
import type { paths } from './schema';

/** 页面接口的根路径(13 §2.6:只给页面用 /api/v1)。 */
export const API_BASE = '/api/v1';
/** 普通请求 35 秒:长于页面渠道 30 秒查询超时(13 §2.7)。 */
export const DEFAULT_TIMEOUT_MS = 35_000;
const CSRF_COOKIES = ['__Host-df_csrf', 'df_csrf'] as const;
const MUTATING = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

/** 生成类型里的全部路径(P1-03 起随后端接口增长;页面按它做路径与请求、响应体推导)。 */
export type ApiPath = Extract<keyof paths, string>;
export type Method = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';

export interface RequestOptions {
  body?: unknown;
  signal?: AbortSignal;
  timeoutMs?: number;
}

/** 接口错误:`code` 是错误码(页面文案以 errors.ts 映射为准,`message` 只作兜底)。 */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: unknown;
  readonly requestId: string | null;
  readonly retryAfterSeconds: number | null;

  constructor(init: {
    status: number;
    code: string;
    message: string;
    details?: unknown;
    requestId?: string | null;
    retryAfterSeconds?: number | null;
  }) {
    super(init.message);
    this.name = 'ApiError';
    this.status = init.status;
    this.code = init.code;
    this.details = init.details ?? null;
    this.requestId = init.requestId ?? null;
    this.retryAfterSeconds = init.retryAfterSeconds ?? null;
  }
}

type UnauthorizedHandler = (error: ApiError) => void;
let onUnauthorized: UnauthorizedHandler | null = null;
let onActivity: (() => void) | null = null;

/** 401 交给会话模块统一走重新登录(13 §3.4),各页面不自己处理。 */
export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  onUnauthorized = handler;
}

export function setActivityHandler(handler: (() => void) | null): void {
  onActivity = handler;
}

export function readCsrfToken(cookie: string = document.cookie): string | null {
  for (const part of cookie.split(';')) {
    const [rawName, ...rest] = part.trim().split('=');
    if (rawName && (CSRF_COOKIES as readonly string[]).includes(rawName) && rest.length > 0) {
      try { return decodeURIComponent(rest.join('=')); } catch { return null; }
    }
  }
  return null;
}

async function parseError(response: Response): Promise<ApiError> {
  let code = 'http_' + String(response.status);
  let message = response.statusText || '请求失败';
  let details: unknown = null;
  try {
    const body = (await response.json()) as { error?: { code?: string; message?: string; details?: unknown } };
    if (body.error && typeof body.error.code === 'string') {
      code = body.error.code;
      message = body.error.message ?? message;
      details = body.error.details ?? null;
    }
  } catch {
    // 非 JSON 错误体(如反向代理的 502 页面):保留 http_<状态码>。
  }
  const retryAfter = Number(response.headers.get('Retry-After'));
  return new ApiError({
    status: response.status,
    code,
    message,
    details,
    requestId: response.headers.get('X-Request-ID'),
    retryAfterSeconds: Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : null,
  });
}

async function send(method: Method, path: string, options: RequestOptions, csrf: string | null): Promise<Response> {
  const timeout = AbortSignal.timeout(options.timeoutMs ?? DEFAULT_TIMEOUT_MS);
  const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';
  if (csrf !== null) headers['X-CSRF-Token'] = csrf;
  const init: RequestInit = { method, credentials: 'same-origin', headers, signal };
  if (options.body !== undefined) init.body = JSON.stringify(options.body);
  return fetch(API_BASE + path, init);
}

async function csrfFor(method: Method): Promise<string | null> {
  if (!MUTATING.has(method)) return null;
  let token = readCsrfToken();
  if (token === null) {
    // Cookie 缺失时先 GET /me 刷新再发(13 §2.7)。
    await request('GET', '/me');
    token = readCsrfToken();
  }
  if (token === null) {
    throw new ApiError({ status: 0, code: 'csrf_missing', message: '缺少 CSRF Cookie,请刷新页面' });
  }
  return token;
}

/**
 * 发一个页面接口请求;成功返回解析后的 JSON(204 返回 undefined),失败抛 ApiError。
 * 只有 GET 在网络错误时自动重试一次;写请求不自动重试(13 §2.7)。
 */
export async function request<T>(method: Method, path: string, options: RequestOptions = {}): Promise<T> {
  const csrf = await csrfFor(method);
  let response: Response;
  try {
    response = await send(method, path, options, csrf);
  } catch (error) {
    const aborted = error instanceof DOMException && (error.name === 'AbortError' || error.name === 'TimeoutError');
    if (method !== 'GET' || aborted) throw error;
    response = await send(method, path, options, csrf);
  }
  if (!response.ok) {
    const error = await parseError(response);
    if (response.status === 401 && onUnauthorized) onUnauthorized(error);
    throw error;
  }
  onActivity?.();
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

/** The only non-/api/v1 mutation: revoke the current browser session. */
export async function signOut(): Promise<void> {
  const csrf = await csrfFor('POST');
  if (!csrf) throw new ApiError({ status: 0, code: 'csrf_missing', message: '缺少请求验证信息' });
  const response = await fetch('/sso/logout', {
    method: 'POST', credentials: 'same-origin',
    headers: { 'X-CSRF-Token': csrf },
    signal: AbortSignal.timeout(DEFAULT_TIMEOUT_MS),
  });
  if (!response.ok) throw await parseError(response);
}

/** Multipart writes use the same CSRF and error handling, with no automatic retry. */
export async function uploadForm<T>(path: string, body: FormData, signal?: AbortSignal): Promise<T> {
  const csrf = await csrfFor('POST');
  if (!csrf) throw new ApiError({ status: 0, code: 'csrf_missing', message: '缺少请求验证信息' });
  const timeout = AbortSignal.timeout(120_000);
  const response = await fetch(API_BASE + path, {
    method: 'POST', credentials: 'same-origin', body,
    headers: { Accept: 'application/json', 'X-CSRF-Token': csrf },
    signal: signal ? AbortSignal.any([signal,timeout]) : timeout,
  });
  if (!response.ok) {
    const error = await parseError(response);
    if (response.status === 401) onUnauthorized?.(error);
    throw error;
  }
  onActivity?.();
  return await response.json() as T;
}
