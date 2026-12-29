import { Result } from 'antd';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, request } from '../api/client';
import { errorMessage } from '../api/errors';
import { RequestError } from './RequestState';

const FIRST_ID = '00000000-0000-4000-8000-000000004201';
const SECOND_ID = '00000000-0000-4000-8000-000000004202';
const PATH = '/catalog/search?q=synthetic&kinds=dataset&limit=5';
const SUCCESS = '已复制请求编号';
const FAILURE = '复制失败，请手动选择并复制请求编号。';
const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
const writeText = vi.fn<(text: string) => Promise<void>>();
const transport = vi.fn<(input: string, init: RequestInit) => Promise<Response>>();
let expectedRequests = 0;

function apiError(id: string | null, status = 503, code = 'engine_unavailable'): ApiError {
  return new ApiError({
    status, code, message: '普通合成服务说明，不是请求编号。',
    details: { limit: 20 }, requestId: id,
  });
}

function copyButton(scope: HTMLElement = document.body): HTMLElement {
  return within(scope).getByRole('button', { name: '复制请求编号' });
}

function noFeedback(scope: HTMLElement = document.body): void {
  expect(within(scope).queryByText(SUCCESS)).toBeNull();
  expect(within(scope).queryByText(FAILURE)).toBeNull();
}

function pendingWrite(): { promise: Promise<void>; resolve: () => void; reject: () => void } {
  let resolve: (() => void) | undefined;
  let reject: ((reason: unknown) => void) | undefined;
  const promise = new Promise<void>((done, fail) => { resolve = done; reject = fail; });
  return {
    promise,
    resolve: () => {
      if (!resolve) throw new Error('Synthetic pending write was not initialized');
      resolve();
    },
    reject: () => {
      if (!reject) throw new Error('Synthetic pending write was not initialized');
      reject(new Error('合成剪贴板故障正文'));
    },
  };
}

async function settle(pending: ReturnType<typeof pendingWrite>, outcome: 'success' | 'failure'): Promise<void> {
  await act(async () => {
    if (outcome === 'success') pending.resolve();
    else pending.reject();
    await Promise.resolve();
  });
}

function selectIdentifier(id: string): void {
  const element = screen.getByText(id, { exact: true });
  const selection = window.getSelection();
  if (!selection) throw new Error('Expected a normal DOM selection');
  const range = document.createRange();
  range.selectNodeContents(element);
  selection.removeAllRanges();
  selection.addRange(range);
  expect(selection.toString()).toBe(id);
  selection.removeAllRanges();
}

beforeEach(() => {
  expectedRequests = 0;
  writeText.mockReset().mockResolvedValue(undefined);
  transport.mockReset().mockImplementation(async () => {
    throw new Error('No real request is allowed in a request-error presentation test');
  });
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  vi.stubGlobal('fetch', transport);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
});

afterEach(() => {
  try {
    expect(transport).toHaveBeenCalledTimes(expectedRequests);
    for (const [url, init] of transport.mock.calls) {
      expect(url).toBe('/api/v1' + PATH);
      expect(init.method).toBe('GET');
      expect(init.body).toBeUndefined();
    }
  } finally {
    cleanup();
    window.getSelection()?.removeAllRanges();
    if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor);
    else Reflect.deleteProperty(navigator, 'clipboard');
    vi.unstubAllGlobals();
  }
});

it.each([
  { status: 422, code: 'validation_failed', id: FIRST_ID },
  { status: 503, code: 'engine_unavailable', id: SECOND_ID },
])('copies the actual response-header UUID after an ordinary $status GET', async ({ status, code, id }) => {
  expectedRequests = 1;
  transport.mockResolvedValueOnce(new Response(JSON.stringify({
    error: { code, message: '普通合成服务说明，不是请求编号。', details: { limit: 20 } },
  }), { status, headers: { 'Content-Type': 'application/json', 'X-Request-ID': id } }));
  const error = await request<unknown>('GET', PATH).catch((value: unknown) => value);
  expect(error).toBeInstanceOf(ApiError);
  if (!(error instanceof ApiError)) throw new Error('Expected the original client ApiError');
  expect(error.requestId).toBe(id);
  expect(error.status).toBe(status);
  expect(error.code).toBe(code);
  expect(error.details).toEqual({ limit: 20 });
  const init = transport.mock.calls[0]?.[1];
  expect(init?.credentials).toBe('same-origin');
  expect(new Headers(init?.headers).has('X-Request-ID')).toBe(false);
  const view = render(<RequestError error={error} />);
  expect(screen.getByText(errorMessage(error))).toBeTruthy();
  expect(screen.getByText('请求编号')).toBeTruthy();
  expect(screen.getByText(id, { exact: true })).toBeTruthy();
  expect(view.container.textContent).not.toContain(error.message);
  expect(writeText).not.toHaveBeenCalled();
  fireEvent.click(copyButton());
  await waitFor(() => expect(writeText.mock.calls).toEqual([[id]]));
  await screen.findByText(SUCCESS);
  expect(transport).toHaveBeenCalledTimes(1);
});

it('keeps two displayed errors and their copied UUIDs independent', async () => {
  render(<>
    <section aria-label="左侧普通错误"><RequestError error={apiError(FIRST_ID)} /></section>
    <section aria-label="右侧普通错误"><RequestError error={apiError(SECOND_ID)} /></section>
  </>);
  const left = screen.getByRole('region', { name: '左侧普通错误' });
  const right = screen.getByRole('region', { name: '右侧普通错误' });
  expect(within(left).getByText(FIRST_ID)).toBeTruthy();
  expect(within(left).queryByText(SECOND_ID)).toBeNull();
  expect(within(right).getByText(SECOND_ID)).toBeTruthy();
  expect(writeText).not.toHaveBeenCalled();
  fireEvent.click(copyButton(left));
  await within(left).findByText(SUCCESS);
  noFeedback(right);
  fireEvent.click(copyButton(right));
  await within(right).findByText(SUCCESS);
  expect(writeText.mock.calls).toEqual([[FIRST_ID], [SECOND_ID]]);
});

it('does not share clipboard feedback between equal UUIDs in separate errors', async () => {
  const pending = pendingWrite();
  writeText.mockImplementationOnce(() => pending.promise);
  render(<>
    <section aria-label="第一处普通错误"><RequestError error={apiError(FIRST_ID)} /></section>
    <section aria-label="第二处普通错误"><RequestError error={apiError(FIRST_ID)} /></section>
  </>);
  const first = screen.getByRole('region', { name: '第一处普通错误' });
  const second = screen.getByRole('region', { name: '第二处普通错误' });
  fireEvent.click(copyButton(first));
  fireEvent.click(copyButton(second));
  await within(second).findByText(SUCCESS);
  noFeedback(first);
  await settle(pending, 'failure');
  await within(first).findByText(FAILURE);
  expect(within(second).getByText(SUCCESS)).toBeTruthy();
  expect(within(second).queryByText(FAILURE)).toBeNull();
  expect(writeText.mock.calls).toEqual([[FIRST_ID], [FIRST_ID]]);
});

it.each([
  { identity: 'different UUID', id: SECOND_ID },
  { identity: 'same UUID', id: FIRST_ID },
])('clears completed feedback when a new error has the $identity', async ({ id }) => {
  const view = render(<RequestError error={apiError(FIRST_ID)} />);
  fireEvent.click(copyButton());
  await screen.findByText(SUCCESS);
  view.rerender(<RequestError error={apiError(id)} />);
  noFeedback();
  expect(screen.getByText(id, { exact: true })).toBeTruthy();
  fireEvent.click(copyButton());
  await waitFor(() => expect(writeText.mock.calls).toEqual([[FIRST_ID], [id]]));
  await screen.findByText(SUCCESS);
});

it.each([
  { outcome: 'success' as const, identity: 'different UUID', id: SECOND_ID },
  { outcome: 'failure' as const, identity: 'different UUID', id: SECOND_ID },
  { outcome: 'success' as const, identity: 'same UUID', id: FIRST_ID },
  { outcome: 'failure' as const, identity: 'same UUID', id: FIRST_ID },
])('ignores a late $outcome after replacement with the $identity', async ({ outcome, id }) => {
  const pending = pendingWrite();
  writeText.mockImplementationOnce(() => pending.promise);
  const view = render(<RequestError error={apiError(FIRST_ID)} />);
  fireEvent.click(copyButton());
  expect(writeText.mock.calls).toEqual([[FIRST_ID]]);
  view.rerender(<RequestError error={apiError(id)} />);
  noFeedback();
  await settle(pending, outcome);
  noFeedback();
  expect(screen.getByText(id, { exact: true })).toBeTruthy();
  fireEvent.click(copyButton());
  await waitFor(() => expect(writeText.mock.calls).toEqual([[FIRST_ID], [id]]));
  await screen.findByText(SUCCESS);
});

it.each(['success', 'failure'] as const)('invalidates the old copy on manual retry before late %s', async outcome => {
  const pending = pendingWrite();
  writeText.mockImplementationOnce(() => pending.promise);
  const retry = vi.fn<() => void>();
  const originalError = apiError(FIRST_ID);
  const view = render(<RequestError error={originalError} retry={retry} />);
  fireEvent.click(copyButton());
  fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }));
  expect(retry).toHaveBeenCalledTimes(1);
  view.rerender(<RequestError error={originalError} retry={retry} />);
  expect(screen.queryByText(FIRST_ID, { exact: true })).toBeNull();
  const staleCopy = screen.queryByRole('button', { name: '复制请求编号' });
  if (staleCopy) fireEvent.click(staleCopy);
  expect(writeText.mock.calls).toEqual([[FIRST_ID]]);
  await settle(pending, outcome);
  noFeedback();
  view.rerender(<RequestError error={apiError(FIRST_ID)} retry={retry} />);
  fireEvent.click(copyButton());
  await waitFor(() => expect(writeText.mock.calls).toEqual([[FIRST_ID], [FIRST_ID]]));
  await screen.findByText(SUCCESS);
  expect(retry).toHaveBeenCalledTimes(1);
});

it.each(['rejects', 'throws'] as const)('keeps the UUID selectable when the clipboard %s', async mode => {
  if (mode === 'rejects') writeText.mockRejectedValueOnce(new Error('合成剪贴板故障正文'));
  else writeText.mockImplementationOnce(() => { throw new Error('合成剪贴板故障正文'); });
  const view = render(<RequestError error={apiError(FIRST_ID)} />);
  fireEvent.click(copyButton());
  await screen.findByText(FAILURE);
  expect(writeText.mock.calls).toEqual([[FIRST_ID]]);
  expect(view.container.textContent).not.toContain('合成剪贴板故障正文');
  expect(screen.queryByText(SUCCESS)).toBeNull();
  selectIdentifier(FIRST_ID);
});

it('reports an unavailable clipboard without hiding or inventing an identifier', async () => {
  Reflect.deleteProperty(navigator, 'clipboard');
  render(<RequestError error={apiError(FIRST_ID)} />);
  expect(writeText).not.toHaveBeenCalled();
  fireEvent.click(copyButton());
  await screen.findByText(FAILURE);
  expect(writeText).not.toHaveBeenCalled();
  expect(screen.queryByText(SUCCESS)).toBeNull();
  selectIdentifier(FIRST_ID);
});

it('omits absent, legacy and invalid UUIDs without replacing them', () => {
  const ids = [
    null, '', 'req-42', '00000000-0000-0000-0000-000000000000',
    'ffffffff-ffff-ffff-ffff-ffffffffffff', FIRST_ID + ' ', FIRST_ID + '\n',
  ];
  for (const id of ids) {
    const view = render(<RequestError error={apiError(id)} />);
    expect(screen.queryByRole('button', { name: '复制请求编号' })).toBeNull();
    expect(screen.queryByText('请求编号')).toBeNull();
    if (id) expect(view.container.textContent).not.toContain(id);
    expect(writeText).not.toHaveBeenCalled();
    noFeedback();
    view.unmount();
  }
});

it('preserves uppercase and other valid UUID versions as supplied bytes', async () => {
  const ids = [
    'ABCDEF12-ABCD-4ABC-8ABC-ABCDEF124203',
    'abcdef12-abcd-1abc-8abc-abcdef124204',
    'abcdef12-abcd-8abc-babc-abcdef124205',
  ];
  for (const [index, id] of ids.entries()) {
    const view = render(<RequestError error={apiError(id)} />);
    expect(screen.getByText(id, { exact: true })).toBeTruthy();
    fireEvent.click(copyButton());
    await screen.findByText(SUCCESS);
    expect(writeText).toHaveBeenNthCalledWith(index + 1, id);
    view.unmount();
  }
});

it('keeps an ordinary non-API error generic with only its original manual retry', () => {
  const retry = vi.fn<() => void>();
  const view = render(<RequestError error={new Error('合成异常正文不应展示')} retry={retry} />);
  expect(screen.getByText('请求未完成，请检查网络后重试。')).toBeTruthy();
  expect(screen.queryByRole('button', { name: '复制请求编号' })).toBeNull();
  expect(view.container.textContent).not.toContain('合成异常正文不应展示');
  fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }));
  expect(retry).toHaveBeenCalledTimes(1);
  expect(writeText).not.toHaveBeenCalled();
});

it.each([
  { status: 404, code: 'dataset_not_found', shape: '404' },
  { status: 403, code: 'permission_denied', shape: '403' },
  { status: 422, code: 'dataset_not_found', shape: '404' },
])('preserves the existing $status $code result without adding retry', async ({ status, code, shape }) => {
  const retry = vi.fn<() => void>();
  const error = apiError(FIRST_ID, status, code);
  const view = render(<RequestError error={error} retry={retry} />);
  expect(view.container.querySelector('.ant-result-' + shape)).not.toBeNull();
  if (shape === '404') expect(screen.getByText(/找不到该对象，或你没有权限查看。?/)).toBeTruthy();
  else expect(screen.getByText(errorMessage(error))).toBeTruthy();
  expect(screen.queryByRole('button', { name: /重\s*试/ })).toBeNull();
  expect(retry).not.toHaveBeenCalled();
  expect(writeText).not.toHaveBeenCalled();
  fireEvent.click(copyButton());
  await screen.findByText(SUCCESS);
  expect(writeText.mock.calls).toEqual([[FIRST_ID]]);
  expect(retry).not.toHaveBeenCalled();
  const withoutId = apiError(null, status, code);
  view.rerender(<RequestError error={withoutId} retry={retry} />);
  const original = render(<Result status={shape === '404' ? '404' : '403'}
    title={shape === '404' ? '找不到该对象，或你没有权限查看' : errorMessage(withoutId)} />);
  const subtitleShape = (container: HTMLElement) => Array.from(container.querySelectorAll('.ant-result-subtitle'),
    (element) => ({ text: element.textContent, childCount: element.childElementCount }));
  expect(subtitleShape(view.container)).toEqual(subtitleShape(original.container));
  original.unmount();
  expect(view.container.textContent).not.toContain(FIRST_ID);
  expect(screen.queryByText('请求编号')).toBeNull();
  expect(screen.queryByRole('button', { name: '复制请求编号' })).toBeNull();
  expect(screen.queryByRole('button', { name: /重\s*试/ })).toBeNull();
  noFeedback();
  expect(writeText.mock.calls).toEqual([[FIRST_ID]]);
});

it('removes copied feedback and the previous UUID when the next error has none', async () => {
  const view = render(<RequestError error={apiError(FIRST_ID)} />);
  fireEvent.click(copyButton());
  await screen.findByText(SUCCESS);
  view.rerender(<RequestError error={apiError(null, 422, 'validation_failed')} />);
  noFeedback();
  expect(screen.queryByText(FIRST_ID)).toBeNull();
  expect(screen.queryByRole('button', { name: '复制请求编号' })).toBeNull();
  expect(writeText.mock.calls).toEqual([[FIRST_ID]]);
});

it('ignores a pending copy after unmount without affecting the next error instance', async () => {
  const pending = pendingWrite();
  writeText.mockImplementationOnce(() => pending.promise);
  const first = render(<RequestError error={apiError(FIRST_ID)} />);
  fireEvent.click(copyButton());
  first.unmount();
  render(<RequestError error={apiError(SECOND_ID)} />);
  await settle(pending, 'success');
  noFeedback();
  expect(screen.queryByText(FIRST_ID)).toBeNull();
  fireEvent.click(copyButton());
  await waitFor(() => expect(writeText.mock.calls).toEqual([[FIRST_ID], [SECOND_ID]]));
  await screen.findByText(SUCCESS);
});
