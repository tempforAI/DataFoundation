import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { API_BASE, ApiError, readCsrfToken, request, setUnauthorizedHandler } from './client';

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
}

const transport = vi.fn<(input: string, init: RequestInit) => Promise<Response>>();

function call(index: number): [string, RequestInit] {
  const args = transport.mock.calls[index];
  if (args === undefined) throw new Error(`没有第 ${String(index)} 次调用`);
  return args;
}

beforeEach(() => {
  transport.mockReset();
  vi.stubGlobal('fetch', transport);
  document.cookie = '__Host-df_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT';
  document.cookie = 'df_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT';
});

afterEach(() => {
  vi.unstubAllGlobals();
  setUnauthorizedHandler(null);
});

describe('request', () => {
  it('同站凭证、接口根路径、解析 JSON', async () => {
    transport.mockResolvedValueOnce(json(200, { ok: true }));
    await expect(request('GET', '/me')).resolves.toEqual({ ok: true });
    const [url, init] = call(0);
    expect(url).toBe(API_BASE + '/me');
    expect(init.credentials).toBe('same-origin');
    expect(new Headers(init.headers).get('X-CSRF-Token')).toBeNull();
  });

  it('改状态请求带 CSRF 头(双提交)', async () => {
    document.cookie = 'df_csrf=tok-1';
    transport.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await expect(request('POST', '/sources', { body: { name: 'a' } })).resolves.toBeUndefined();
    const init = call(0)[1];
    expect(new Headers(init.headers).get('X-CSRF-Token')).toBe('tok-1');
    expect(init.body).toBe('{"name":"a"}');
  });

  it('缺 CSRF Cookie 时先 GET /me 刷新,仍缺则不发写请求', async () => {
    transport.mockResolvedValueOnce(json(200, {}));
    await expect(request('DELETE', '/sources/1')).rejects.toMatchObject({ code: 'csrf_missing' });
    expect(transport).toHaveBeenCalledTimes(1);
    expect(call(0)[0]).toBe(API_BASE + '/me');
  });

  it('错误体统一解析,带请求编号与 Retry-After', async () => {
    transport.mockResolvedValueOnce(
      json(429, { error: { code: 'rate_limited', message: '太频繁', details: { limit: 5 } } }, {
        'X-Request-ID': 'req-9',
        'Retry-After': '7',
      }),
    );
    const error = await request('GET', '/catalog').catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 429, code: 'rate_limited', requestId: 'req-9', retryAfterSeconds: 7 });
  });

  it('非 JSON 错误体回退为 http_<状态码>', async () => {
    transport.mockResolvedValueOnce(new Response('<html>bad gateway</html>', { status: 502 }));
    await expect(request('GET', '/x')).rejects.toMatchObject({ code: 'http_502', requestId: null });
  });

  it('401 交给会话模块', async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    transport.mockResolvedValueOnce(json(401, { error: { code: 'unauthenticated', message: '' } }));
    await expect(request('GET', '/me')).rejects.toBeInstanceOf(ApiError);
    expect(handler).toHaveBeenCalledOnce();
  });

  it('GET 网络错误重试一次,写请求不重试', async () => {
    transport.mockRejectedValueOnce(new TypeError('network')).mockResolvedValueOnce(json(200, [1]));
    await expect(request('GET', '/list')).resolves.toEqual([1]);
    expect(transport).toHaveBeenCalledTimes(2);

    document.cookie = 'df_csrf=tok';
    transport.mockReset();
    transport.mockRejectedValueOnce(new TypeError('network'));
    await expect(request('PUT', '/x', { body: {} })).rejects.toBeInstanceOf(TypeError);
    expect(transport).toHaveBeenCalledTimes(1);
  });
});

describe('readCsrfToken', () => {
  it('优先 __Host- 前缀,兼容内网 HTTP 试用的 df_csrf', () => {
    expect(readCsrfToken('a=1; __Host-df_csrf=x%3Dy')).toBe('x=y');
    expect(readCsrfToken('df_csrf=z')).toBe('z');
    expect(readCsrfToken('other=1')).toBeNull();
  });
});
