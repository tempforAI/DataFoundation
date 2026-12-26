// Login loop counters are non-secret query markers, scoped to the return URL.
// Only a local /app/ path can be returned; no cookies/credentials are stored in JS.
const RETRY = '_df_login_retry';
const STARTED = '_df_login_started';
const SAFE = /^\/app\/[A-Za-z0-9_~./-]*$/;

export function localTarget(path: string, search: string): URL {
  const url = new URL('/app/', 'https://local.invalid');
  if (SAFE.test(path) && !path.split('/').some((s) => s === '.' || s === '..')) {
    url.pathname = path;
    if (search.startsWith('?') && !Array.from(search).some((c) => c.charCodeAt(0) <= 32 || c.charCodeAt(0) === 127 || c === '\\')) url.search = search;
  }
  return url;
}

export function nextLogin(path: string, search: string, now: number): string | null {
  const url = localTarget(path, search);
  const started = Number(url.searchParams.get(STARTED));
  const old = Number(url.searchParams.get(RETRY));
  const active = Number.isSafeInteger(started) && started > 0 && started <= now && now - started < 60_000;
  const count = active && Number.isInteger(old) && old >= 1 && old <= 2 ? old + 1 : 1;
  if (count >= 3) return null;
  url.searchParams.set(RETRY, String(count));
  url.searchParams.set(STARTED, String(active ? started : now));
  return '/sso/login?target=' + encodeURIComponent(url.pathname + url.search);
}

export function cleanTarget(path: string, search: string): string {
  const url = localTarget(path, search);
  url.searchParams.delete(RETRY);
  url.searchParams.delete(STARTED);
  return url.pathname + url.search;
}

export function mainLink(value: string): string | undefined {
  try {
    const url = new URL(value);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return undefined;
    return url.href;
  } catch {
    return undefined;
  }
}
