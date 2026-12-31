import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ReactElement } from 'react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router';
import { ApiError } from '../../api/client';
import type * as ClientModule from '../../api/client';
import { SessionProvider } from '../../app/session';
import type { Me } from '../../app/session';
import { SourceNew } from './SourceNew';
import type { Source, SourceInput } from './types';

// Only a fixed in-memory /me projection and explicit file-source saves are allowed.
// These are ordinary synthetic form cases, not connection, credential or ACL tests.
const mock = vi.hoisted(() => ({
  request: vi.fn<(method: string, path: string, options?: ClientModule.RequestOptions) => Promise<unknown>>(),
}));
vi.mock('../../api/client', async () => ({
  ...await vi.importActual<typeof ClientModule>('../../api/client'),
  request: mock.request,
}));

const NAME = 'C68 文件源';
const SAVED_ID = '68000000-0000-4000-8000-000000000003';
const ME: Me = {
  user: { id: '68000000-0000-4000-8000-000000000001', name: 'C68 fixture', email: 'c68@synthetic.invalid', identity: 'member' },
  tenant: { id: '68000000-0000-4000-8000-000000000002', name: 'C68 synthetic tenant' },
  session: { expires_at: '2099-01-01T00:00:00Z', idle_timeout_seconds: 3600 },
  deployment: { mode: 'single', tier: 1, worker: true, lake_enabled: false, proxy_enabled: false, push_enabled: false, phase_features: [] },
  features: ['df.source.manage'],
  limits: {
    web: { max_rows: 200, timeout_seconds: 30 },
    sql: { max_rows: 200, timeout_seconds: 30 },
    export: { max_rows: 200, timeout_seconds: 30 },
  },
  notices: [], timezone: 'UTC', week_start: 'monday',
  versions: { app: '1.0.0' }, zens: { web_url: 'https://synthetic.invalid' },
  ai: { enabled: false, provider: 'none', model: null },
};

// §06 2.1 lists fourteen exact reserved words. Each grouped test must pass
// every member, rather than reporting each word or boundary as another test.
const RESERVED = [
  'raw', 'dwd', 'dws', 'ads', 'zens', 'result', 'lake',
  'main', 'temp', 'system', 'memory', 'information_schema', 'pg_catalog', 'df',
];
const PREFIXED = ['src_', 'src_erp', '_df', '_dfx'];
const INVALID_SHAPES = [
  'a', 'Erp', 'eRp', '1erp', '_erp', 'erp-key', 'erp key',
  ' erp', 'erp ', '企业', 'e'.repeat(33),
];
const LEGAL_NEAR_MISSES = ['e2', 'erp_2', 'raw_2', 'src', 'xsrc_erp', 'df_erp', 'e'.repeat(32)];

function sourceReply(key: string): Source {
  return {
    id: SAVED_ID, key, name: NAME, type: 'file', description: '',
    config: {}, config_redacted: false, credentials: {}, network: { mode: 'direct' }, my_actions: ['discover', 'manage'],
    allow_actions: false, max_concurrency: 4, query_timeout_seconds: 30,
    lifecycle: 'draft', config_version: 1,
    connectivity: { status: 'unknown', category: '', checked_at: null, config_version_tested: null, needs_retest: true },
    discovery: { status: 'never', discovered_at: null, last_seq: null, truncated: false },
    owner: { id: ME.user.id, name: ME.user.name },
    created_at: '2026-12-31T00:00:00Z', updated_at: '2026-12-31T00:00:00Z',
  };
}

function bodyFor(key: string): SourceInput {
  return {
    key, name: NAME, description: '', type: 'file', config: {}, credentials: {},
    allow_actions: false, query_timeout_seconds: 30,
  };
}

function installRequests(replies: readonly (Source | ApiError)[] = []): void {
  let saveIndex = 0;
  mock.request.mockReset();
  mock.request.mockImplementation((method, path) => {
    if (method === 'GET' && path === '/me') return Promise.resolve(ME);
    if (method === 'POST' && path === '/sources') {
      const reply = replies[saveIndex];
      saveIndex += 1;
      if (reply instanceof ApiError) return Promise.reject(reply);
      if (reply) return Promise.resolve(reply);
    }
    return Promise.reject(new Error('Unexpected in-memory request: ' + method + ' ' + path));
  });
}

function expectRequests(expected: readonly (readonly [string, string])[]): void {
  expect(mock.request.mock.calls.map(([method, path]) => [method, path])).toEqual(expected);
}

function SavedDestination(): ReactElement {
  const location = useLocation();
  return <output aria-label="保存后位置">{location.pathname}</output>;
}

async function openFileSource(): Promise<ReturnType<typeof render>> {
  const view = render(<MemoryRouter initialEntries={['/sources/new']}>
    <SessionProvider><Routes>
      <Route path="/sources/new" element={<SourceNew />} />
      <Route path="/sources/:id" element={<SavedDestination />} />
    </Routes></SessionProvider>
  </MemoryRouter>);
  await screen.findByRole('heading', { name: '新建数据源' });
  // The original page defaults to another type. Select only the already visible
  // positive file option, and never operate any connection/test control.
  const type = screen.getAllByRole('combobox')[0];
  if (!type) throw new Error('Missing original source type selector');
  fireEvent.mouseDown(type);
  fireEvent.click(await screen.findByText('文件', { selector: '.ant-select-item-option-content' }));
  await screen.findByText(/^保存文件草稿后/);
  fireEvent.change(screen.getByRole('textbox', { name: '名称' }), { target: { value: NAME } });
  expect(screen.queryByRole('button', { name: /测\s*试\s*草\s*稿/ })).toBeNull();
  expectRequests([['GET', '/me']]);
  return view;
}

function keyInput(): HTMLInputElement {
  return screen.getByRole<HTMLInputElement>('textbox', { name: '源键' });
}

function saveButton(): HTMLButtonElement {
  return screen.getByRole<HTMLButtonElement>('button', { name: /保\s*存\s*为\s*草\s*稿/ });
}

async function expectInvalid(input: HTMLInputElement, reason: RegExp): Promise<void> {
  // aria-invalid changes with the input event. The wait below only accommodates
  // Ant Design's help-list rendering, not a server-side validation response.
  expect(input.getAttribute('aria-invalid')).toBe('true');
  expect(input.getAttribute('aria-describedby')?.split(/\s+/)).toEqual(
    expect.arrayContaining(['source-key-rules', 'source-key-feedback']),
  );
  await waitFor(() => {
    const feedback = document.getElementById('source-key-feedback');
    expect(feedback?.getAttribute('role')).toBe('status');
    expect(feedback?.textContent).toMatch(reason);
  });
}

beforeEach(() => {
  installRequests();
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, media: '', onchange: null,
    addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  vi.stubGlobal('ResizeObserver', class {
    observe = vi.fn();
    unobserve = vi.fn();
    disconnect = vi.fn();
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('shows complete rules and a neutral empty field without changing empty-save guarding', async () => {
  await openFileSource();
  const input = keyInput();
  expect(input.value).toBe('');
  expect(input.getAttribute('aria-invalid')).not.toBe('true');
  expect(document.getElementById('source-key-feedback')).toBeNull();
  const rules = document.getElementById('source-key-rules');
  for (const part of ['小写字母开头', '2–32', '保留字', 'src_', '_df', '保存后不可直接修改', '重名', '服务器']) {
    expect(rules?.textContent).toContain(part);
  }
  expect(input.getAttribute('aria-describedby')?.split(/\s+/)).toContain('source-key-rules');
  expect(saveButton().disabled).toBe(false);
  expectRequests([['GET', '/me']]);
  fireEvent.click(saveButton());
  await screen.findByText(/源键须以小写字母开头/);
  expectRequests([['GET', '/me']]);
  expect(screen.queryByLabelText('保存后位置')).toBeNull();
});

it('rejects all fourteen reserved source keys immediately and never posts them', async () => {
  await openFileSource();
  const input = keyInput();
  expect(RESERVED).toHaveLength(14);
  for (const key of RESERVED) {
    fireEvent.change(input, { target: { value: key } });
    expect(input.value).toBe(key);
    await expectInvalid(input, /保留字/);
    expect(saveButton().disabled).toBe(false);
    expectRequests([['GET', '/me']]);
    fireEvent.click(saveButton());
    expectRequests([['GET', '/me']]);
    expect(screen.queryByLabelText('保存后位置')).toBeNull();
  }
});

it('explains both reserved prefixes immediately and never posts their grouped examples', async () => {
  await openFileSource();
  const input = keyInput();
  for (const key of PREFIXED) {
    fireEvent.change(input, { target: { value: key } });
    await expectInvalid(input, /src_.*_df/);
    expect(saveButton().disabled).toBe(false);
    expectRequests([['GET', '/me']]);
    fireEvent.click(saveButton());
    expectRequests([['GET', '/me']]);
    expect(screen.queryByLabelText('保存后位置')).toBeNull();
  }
});

it('keeps the original case first-character character-set and length boundaries local', async () => {
  await openFileSource();
  const input = keyInput();
  expect(input.maxLength).toBe(32);
  for (const key of INVALID_SHAPES) {
    // A synthetic change event also checks 33 characters against the existing
    // regex guard; this is not a claim about real-browser maxLength typing.
    fireEvent.change(input, { target: { value: key } });
    await expectInvalid(input, /小写字母.*2–32/);
    expectRequests([['GET', '/me']]);
    fireEvent.click(saveButton());
    expectRequests([['GET', '/me']]);
    expect(screen.queryByLabelText('保存后位置')).toBeNull();
  }
});

it('clears local errors on correction and reports an edited empty key without extra requests', async () => {
  await openFileSource();
  const input = keyInput();
  fireEvent.change(input, { target: { value: 'raw' } });
  await expectInvalid(input, /保留字/);
  fireEvent.change(input, { target: { value: 'erp_2' } });
  expect(input.value).toBe('erp_2');
  expect(input.getAttribute('aria-invalid')).toBe('false');
  expect(input.getAttribute('aria-describedby')).toBe('source-key-rules');
  await waitFor(() => expect(document.getElementById('source-key-feedback')).toBeNull());
  expectRequests([['GET', '/me']]);
  fireEvent.change(input, { target: { value: '' } });
  await expectInvalid(input, /小写字母.*2–32/);
  fireEvent.click(saveButton());
  expectRequests([['GET', '/me']]);
  fireEvent.change(input, { target: { value: 'erp_2' } });
  fireEvent.blur(input);
  expect(input.getAttribute('aria-invalid')).toBe('false');
  await waitFor(() => expect(document.getElementById('source-key-feedback')).toBeNull());
  expect(screen.queryByText(/源键可用|源键已通过|当前源键可用/)).toBeNull();
  expectRequests([['GET', '/me']]);
  expect(saveButton().disabled).toBe(false);
});

it('preserves explicit file draft saves for legal near misses and both valid length boundaries', async () => {
  for (const key of LEGAL_NEAR_MISSES) {
    installRequests([sourceReply(key)]);
    const view = await openFileSource();
    const input = keyInput();
    fireEvent.change(input, { target: { value: key } });
    expect(input.value).toBe(key);
    expect(input.getAttribute('aria-invalid')).not.toBe('true');
    expect(saveButton().disabled).toBe(false);
    expectRequests([['GET', '/me']]);
    fireEvent.click(saveButton());
    expect((await screen.findByLabelText('保存后位置')).textContent).toBe('/sources/' + SAVED_ID);
    expectRequests([['GET', '/me'], ['POST', '/sources']]);
    expect(mock.request).toHaveBeenNthCalledWith(2, 'POST', '/sources', { body: bodyFor(key) });
    view.unmount();
  }
});

it('keeps duplicate detection at explicit save and requires another explicit save after manual correction', async () => {
  installRequests([
    new ApiError({ status: 409, code: 'source_key_taken', message: 'Synthetic source key duplicate' }),
    sourceReply('erp_3'),
  ]);
  await openFileSource();
  const input = keyInput();
  fireEvent.change(input, { target: { value: 'erp_2' } });
  fireEvent.blur(input);
  expectRequests([['GET', '/me']]);
  fireEvent.click(saveButton());
  await screen.findByText('source_key_taken');
  await waitFor(() => expect(saveButton().disabled).toBe(false));
  expect(input.value).toBe('erp_2');
  expect((screen.getByRole('textbox', { name: '名称' }) as HTMLInputElement).value).toBe(NAME);
  expect(screen.queryByLabelText('保存后位置')).toBeNull();
  expectRequests([['GET', '/me'], ['POST', '/sources']]);
  expect(mock.request).toHaveBeenNthCalledWith(2, 'POST', '/sources', { body: bodyFor('erp_2') });
  fireEvent.change(input, { target: { value: 'erp_3' } });
  fireEvent.blur(input);
  expect(screen.queryByText('source_key_taken')).toBeNull();
  expect(input.value).toBe('erp_3');
  expect(input.getAttribute('aria-invalid')).not.toBe('true');
  expectRequests([['GET', '/me'], ['POST', '/sources']]);
  fireEvent.click(saveButton());
  expect((await screen.findByLabelText('保存后位置')).textContent).toBe('/sources/' + SAVED_ID);
  expectRequests([['GET', '/me'], ['POST', '/sources'], ['POST', '/sources']]);
  expect(mock.request).toHaveBeenNthCalledWith(3, 'POST', '/sources', { body: bodyFor('erp_3') });
});
