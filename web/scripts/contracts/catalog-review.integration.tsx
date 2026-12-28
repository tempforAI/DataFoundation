import { Buffer } from 'node:buffer';
import { spawn } from 'node:child_process';
import type { ChildProcessWithoutNullStreams } from 'node:child_process';
import { createHash } from 'node:crypto';
import process from 'node:process';
import { clearTimeout, setTimeout } from 'node:timers';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { expect, it, vi } from 'vitest';
import type { Me } from '../../src/app/session';
import { Suggestions } from '../../src/features/catalog/Suggestions';

const DATASET = '00000000-0000-0000-0000-000000000064';
const FIRST = '00000000-0000-0000-0000-00000000000a';
const SECOND = '00000000-0000-0000-0000-00000000000b';
const THIRD = '00000000-0000-0000-0000-00000000000c';
const READ = '/api/v1/catalog/suggestions?dataset_id=' + DATASET + '&status=pending&limit=50';
const WRITE = '/api/v1/catalog/suggestions/decide';
const MAX_LINE = 8192;
const MEMBER: Me = {
  user: { id: '00000000-0000-0000-0000-000000000003', name: 'Reviewer', email: 'reviewer@example.test', identity: 'member' },
  tenant: { id: '00000000-0000-0000-0000-000000000001', name: 'Synthetic' },
  features: ['df.dataset.manage'],
  deployment: { mode: 'single', tier: 1, worker: false, phase_features: [], lake_enabled: false, push_enabled: false, proxy_enabled: false },
  ai: { enabled: false, provider: 'fake' }, timezone: 'UTC', week_start: 'monday',
  limits: { sql: { max_rows: 10000, timeout_seconds: 30 }, web: { max_rows: 10000, timeout_seconds: 30 }, export: { max_rows: 1000000, timeout_seconds: 300 } },
  zens: { web_url: '' }, session: { expires_at: '2027-01-01T00:00:00Z', idle_timeout_seconds: 1800 },
  versions: { app: '0.1.0' }, notices: [],
};
// Only this ordinary synthetic session is fixed. Suggestions and api/client are real.
vi.mock('../../src/app/session', () => ({ useSession: () => ({ me: MEMBER }) }));

interface Reply {
  seq: number;
  status: number;
  content_type: string;
  body_b64: string;
  request_sha256: string;
  response_sha256: string;
}
interface Exchange { request: Buffer; response: Buffer; requestSha: string; responseSha: string }
interface Pending { seq: number; request: Buffer; resolve: (reply: Reply) => void; reject: (error: Error) => void }
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (error: Error) => void } {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function digest(value: Buffer): string { return createHash('sha256').update(value).digest('hex'); }
function decode(value: string): Buffer {
  const bytes = Buffer.from(value, 'base64');
  if (bytes.toString('base64') !== value) throw new Error('Non-canonical fixed synthetic response bytes');
  return bytes;
}
function parseReply(line: string): Reply {
  const value: unknown = JSON.parse(line);
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('Invalid fixed reply shape');
  const row = value as Record<string, unknown>;
  if (Object.keys(row).sort().join(',') !== 'body_b64,content_type,request_sha256,response_sha256,seq,status' ||
      !Number.isSafeInteger(row.seq) || row.status !== 200 || row.content_type !== 'application/json' ||
      typeof row.body_b64 !== 'string' || typeof row.request_sha256 !== 'string' ||
      typeof row.response_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(row.request_sha256) ||
      !/^[0-9a-f]{64}$/.test(row.response_sha256)) throw new Error('Invalid fixed synthetic response fields');
  return { seq: row.seq as number, status: row.status, content_type: row.content_type, body_b64: row.body_b64,
    request_sha256: row.request_sha256, response_sha256: row.response_sha256 };
}

/** A single five-step test fixture, not a request proxy, server, or configurable runner. */
class FixedReviewPipe {
  private readonly child: ChildProcessWithoutNullStreams;
  private readonly completed = deferred<undefined>();
  private readonly third = deferred<undefined>();
  private readonly held = deferred<undefined>();
  private readonly closedNotice = deferred<undefined>();
  private readonly guard: ReturnType<typeof setTimeout>;
  private pending: Pending | null = null;
  private output = Buffer.alloc(0);
  private stderrBytes = 0;
  private requested = 0;
  private readonly observedMethods: string[] = [];
  private exchanges: Exchange[] = [];
  private failure: Error | null = null;
  private closed = false;

  constructor() {
    this.child = spawn('python', ['-m', 'tests.support.catalog_review_pipe'], {
      cwd: '../server', // This dedicated workflow always runs from the frozen web checkout.
      env: { PATH: process.env.PATH ?? '', PYTHONPATH: '.', PYTHONUNBUFFERED: '1' },
      shell: false, stdio: ['pipe', 'pipe', 'pipe'],
    });
    // Consume rejections even when an earlier assertion ends the test.
    void this.completed.promise.catch(() => undefined);
    void this.third.promise.catch(() => undefined);
    this.guard = setTimeout(() => this.fail('Fixed synthetic provider exceeded its bounded lifetime'), 40_000);
    this.child.stdout.on('data', (chunk: Buffer) => {
      if (this.failure) return;
      this.output = Buffer.concat([this.output, chunk]);
      for (;;) {
        const end = this.output.indexOf(10);
        if (end < 0) break;
        const bytes = this.output.subarray(0, end);
        this.output = this.output.subarray(end + 1);
        if (bytes.length === 0 || bytes.length > MAX_LINE || bytes.some(byte => byte > 127)) {
          this.fail('Fixed synthetic reply exceeded its ASCII frame bounds'); return;
        }
        try { this.receive(parseReply(bytes.toString('ascii'))); }
        catch { this.fail('Fixed synthetic reply failed its exact contract'); return; }
      }
      if (this.output.length > MAX_LINE) this.fail('Fixed synthetic reply exceeded its line limit');
    });
    this.child.stderr.on('data', (chunk: Buffer) => {
      // Do not print provider stderr, headers, session fixtures, or CSRF values.
      this.stderrBytes += chunk.length;
      if (this.stderrBytes > MAX_LINE) this.fail('Fixed synthetic diagnostic stream exceeded its limit');
    });
    this.child.on('error', () => this.fail('Fixed synthetic provider could not start'));
    this.child.stdin.on('error', () => this.fail('Fixed synthetic input pipe closed unexpectedly'));
    this.child.on('close', (code, signal) => {
      this.closed = true; this.closedNotice.resolve(undefined); clearTimeout(this.guard);
      if (this.failure) { this.completed.reject(this.failure); return; }
      if (code !== 0 || signal !== null || this.requested !== 5 || this.exchanges.length !== 5 ||
          this.pending !== null || this.output.length !== 0 || this.stderrBytes !== 0 ||
          this.observedMethods.join(',') !== 'GET,POST,GET,POST,GET') {
        this.fail('Fixed synthetic provider did not finish exactly five clean exchanges'); return;
      }
      this.completed.resolve(undefined);
    });
  }

  private fail(message: string): Error {
    if (this.failure) return this.failure;
    this.failure = new Error(message);
    this.pending?.reject(this.failure); this.pending = null;
    this.third.reject(this.failure); this.held.resolve(undefined);
    this.completed.reject(this.failure);
    clearTimeout(this.guard);
    if (!this.closed) this.child.kill('SIGTERM');
    return this.failure;
  }
  private receive(reply: Reply): void {
    const pending = this.pending;
    if (!pending || reply.seq !== pending.seq || this.exchanges.length + 1 !== reply.seq) {
      throw new Error('Unexpected fixed synthetic reply order');
    }
    const bytes = decode(reply.body_b64);
    if (bytes.length > MAX_LINE || digest(pending.request) !== reply.request_sha256 ||
        digest(bytes) !== reply.response_sha256) throw new Error('Fixed synthetic byte equality failed');
    this.exchanges.push({ request: pending.request, response: bytes,
      requestSha: reply.request_sha256, responseSha: reply.response_sha256 });
    this.pending = null;
    pending.resolve(reply);
  }

  readonly transport: typeof globalThis.fetch = async (input, init) => {
    if (this.failure) throw this.failure;
    const seq = this.requested + 1;
    const method = seq === 2 || seq === 4 ? 'POST' : 'GET';
    const path = method === 'GET' ? READ : WRITE;
    if (seq > 5 || this.pending || typeof input !== 'string' || input !== path ||
        init?.method !== method || init.credentials !== 'same-origin' || init.signal?.aborted) {
      throw this.fail('Request was outside the fixed five-step normal fixture');
    }
    const headers = Object.fromEntries(new globalThis.Headers(init.headers).entries());
    const keys = Object.keys(headers).sort().join(',');
    if (headers.accept !== 'application/json' ||
        (method === 'GET' ? keys !== 'accept' || init.body !== undefined && init.body !== null
          : keys !== 'accept,content-type,x-csrf-token' || headers['content-type'] !== 'application/json' ||
            headers['x-csrf-token'] !== 'synthetic-review-csrf' || typeof init.body !== 'string')) {
      throw this.fail('Original browser request did not match the fixed normal header/body contract');
    }
    const bytes = method === 'POST' && typeof init.body === 'string' ? Buffer.from(init.body, 'utf8') : Buffer.alloc(0);
    const ids = seq === 2 ? [FIRST, SECOND, THIRD] : [THIRD];
    if (method === 'POST' && bytes.toString('utf8') !== JSON.stringify({ decisions: ids.map(id => ({ id, op: 'accept' })) })) {
      throw this.fail('Original browser request body differed from its explicit current selection');
    }
    const frame = JSON.stringify({ seq, method: init.method, path: input, credentials: init.credentials,
      headers, body_b64: method === 'POST' ? bytes.toString('base64') : null }) + '\n';
    if (Buffer.byteLength(frame, 'utf8') > MAX_LINE || Buffer.from(frame, 'utf8').some(byte => byte > 127)) {
      throw this.fail('Fixed synthetic request exceeded its ASCII frame bounds');
    }
    const result = deferred<Reply>();
    this.requested = seq;
    this.observedMethods.push(init.method);
    this.pending = { seq, request: bytes, resolve: result.resolve, reject: result.reject };
    const abort = () => this.fail('The fixed synthetic browser request was aborted');
    init.signal?.addEventListener('abort', abort, { once: true });
    try {
      this.child.stdin.write(frame, 'ascii');
      if (seq === 5) this.child.stdin.end();
      const reply = await result.promise;
      const responseBytes = decode(reply.body_b64);
      const response = new globalThis.Response(new Uint8Array(responseBytes), {
        status: reply.status, headers: { 'content-type': reply.content_type },
      });
      const cloneBytes = Buffer.from(await response.clone().arrayBuffer());
      if (!cloneBytes.equals(responseBytes) || digest(cloneBytes) !== reply.response_sha256) {
        throw this.fail('The original handler response changed before reaching the browser');
      }
      if (seq === 3) {
        this.third.resolve(undefined);
        await this.held.promise;
      }
      if (this.failure) throw this.failure;
      return response;
    } finally { init.signal?.removeEventListener('abort', abort); }
  };

  get count(): number { return this.requested; }
  get postCount(): number { return this.observedMethods.filter(method => method === 'POST').length; }
  get thirdReceived(): Promise<void> { return this.third.promise; }
  releaseThird(): void { this.held.resolve(undefined); }
  responseAt(seq: number): unknown {
    const exchange = this.exchanges[seq - 1];
    if (!exchange) throw new Error('Missing fixed synthetic exchange');
    const value: unknown = JSON.parse(exchange.response.toString('utf8'));
    return value;
  }
  async finish(): Promise<void> {
    await this.completed.promise;
    if (this.failure) throw this.failure;
    process.stdout.write('catalog-review-crosslayer passed ' + JSON.stringify({
      flows: 1, requests: this.observedMethods.length, gets: this.observedMethods.filter(method => method === 'GET').length, posts: this.postCount, provider_exit: 0,
      byte_pairs: this.exchanges.map(value => ({ request_sha256: value.requestSha, response_sha256: value.responseSha })),
    }) + '\n');
  }
  async dispose(): Promise<void> {
    clearTimeout(this.guard); this.held.resolve(undefined);
    if (!this.closed) {
      this.child.stdin.end(); this.child.kill('SIGTERM');
      const timer = setTimeout(() => { if (!this.closed) this.child.kill('SIGKILL'); }, 1_000);
      await this.closedNotice.promise;
      clearTimeout(timer);
    }
  }
}

function outcome(id: string, expected: '成功' | '未处理'): HTMLElement {
  const report = screen.getByRole('status', { name: '本次处理结果' });
  const row = within(report).getAllByRole('listitem').find(item => item.textContent?.includes(id));
  if (!row) throw new Error('The actual selected ID was absent from its page report');
  expect(within(row).getByText(expected, { exact: true })).toBeTruthy();
  return row;
}

it('carries one human-selected partial review through the original client and fixed in-memory HTTP handlers', async () => {
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  globalThis.document.cookie = '__Host-df_csrf=synthetic-review-csrf; Path=/; Secure; SameSite=Strict';
  const pipe = new FixedReviewPipe();
  vi.stubGlobal('fetch', pipe.transport);
  try {
    render(<MemoryRouter initialEntries={['/catalog/suggestions?dataset_id=' + DATASET]}>
      <Routes><Route path="/catalog/suggestions" element={<Suggestions />} /></Routes>
    </MemoryRouter>);
    await screen.findByRole('checkbox', { name: '选择建议 ' + FIRST }, { timeout: 15_000 });
    expect(pipe.count).toBe(1); expect(pipe.postCount).toBe(0);
    expect(pipe.responseAt(1)).toMatchObject({ total: 3, items: [
      { id: FIRST, dataset: { id: DATASET }, status: 'pending' },
      { id: SECOND, dataset: { id: DATASET }, status: 'pending' },
      { id: THIRD, dataset: { id: DATASET }, status: 'pending' },
    ] });
    for (const id of [FIRST, SECOND, THIRD]) fireEvent.click(screen.getByRole('checkbox', { name: '选择建议 ' + id }));
    fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
    const firstConfirm = await screen.findByRole('dialog', { name: '确认采纳所选建议' });
    expect(pipe.postCount).toBe(0);
    fireEvent.click(within(firstConfirm).getByRole('button', { name: '确认提交' }));
    await screen.findByRole('status', { name: '本次处理结果' });
    await act(async () => { await pipe.thirdReceived; });
    expect(pipe.responseAt(2)).toEqual({ applied: [FIRST, SECOND], failed: [{ id: THIRD, code: 'version_conflict' }] });
    outcome(FIRST, '成功'); outcome(SECOND, '成功');
    expect(within(outcome(THIRD, '未处理')).getByText('原建议依据已更新，请重新核对当前值。')).toBeTruthy();
    expect(pipe.responseAt(3)).toMatchObject({ total: 1, items: [{ id: THIRD, status: 'pending' }] });
    expect(pipe.count).toBe(3); expect(pipe.postCount).toBe(1);
    expect(screen.queryAllByRole('checkbox', { name: /^选择建议 / })).toHaveLength(0);
    const frozen = screen.getByRole('button', { name: '采纳所选建议' });
    expect((frozen as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(frozen);
    expect(pipe.count).toBe(3); expect(pipe.postCount).toBe(1);
    await act(async () => { pipe.releaseThird(); });
    await screen.findByRole('checkbox', { name: '选择建议 ' + THIRD });
    expect(screen.queryByRole('checkbox', { name: '选择建议 ' + FIRST })).toBeNull();
    expect(screen.queryByRole('checkbox', { name: '选择建议 ' + SECOND })).toBeNull();
    expect((screen.getByRole('button', { name: '采纳所选建议' }) as HTMLButtonElement).disabled).toBe(true);
    expect(pipe.postCount).toBe(1);
    fireEvent.click(screen.getByRole('checkbox', { name: '选择建议 ' + THIRD }));
    fireEvent.click(screen.getByRole('button', { name: '采纳所选建议' }));
    const secondConfirm = await screen.findByRole('dialog', { name: '确认采纳所选建议' });
    expect(pipe.postCount).toBe(1);
    fireEvent.click(within(secondConfirm).getByRole('button', { name: '确认提交' }));
    await screen.findByText('本页没有待处理的编目建议', { exact: true });
    await waitFor(() => expect(pipe.count).toBe(5));
    expect(pipe.postCount).toBe(2);
    expect(pipe.responseAt(4)).toEqual({ applied: [THIRD], failed: [] });
    expect(pipe.responseAt(5)).toEqual({ items: [], total: 0 });
    outcome(THIRD, '成功');
    expect(within(screen.getByRole('status', { name: '本次处理结果' })).getAllByRole('listitem')).toHaveLength(1);
    await pipe.finish();
  } finally {
    cleanup();
    await pipe.dispose();
    vi.unstubAllGlobals();
    globalThis.document.cookie = '__Host-df_csrf=; Max-Age=0; Path=/; Secure; SameSite=Strict';
  }
});
