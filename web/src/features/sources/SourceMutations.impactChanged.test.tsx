import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import type * as ClientModule from '../../api/client';
import type { components } from '../../api/schema';
import { SourceMutations } from './SourceMutations';
import type { Source } from './types';

const mocks = vi.hoisted(() => ({ request: vi.fn(), network: vi.fn(), unsaved: vi.fn() }));
vi.mock('../../api/client', async (importOriginal) => ({
  ...await importOriginal<typeof ClientModule>(),
  request: mocks.request,
}));
vi.mock('../../app/session', () => ({ useUnsaved: mocks.unsaved }));

type Impact = components['schemas']['ImpactOut'];
const source: Source = {
  id: '11111111-1111-4111-8111-111111111111',
  key: 'synthetic_inventory',
  name: '合成库存来源',
  description: '仅组件测试的虚构来源',
  type: 'postgresql',
  config: {},
  config_redacted: false,
  credentials: {},
  allow_actions: false,
  max_concurrency: 2,
  query_timeout_seconds: 30,
  lifecycle: 'enabled',
  connectivity: {
    status: 'ok', category: '', checked_at: '2026-12-24T00:00:00Z',
    config_version_tested: 3, needs_retest: false,
  },
  discovery: { status: 'succeeded', discovered_at: '2026-12-24T00:00:00Z', last_seq: 1, truncated: false },
  config_version: 3,
  owner: { id: '44444444-4444-4444-8444-444444444444', name: '合成成员' },
  created_at: '2026-12-24T00:00:00Z',
  updated_at: '2026-12-24T00:00:00Z',
  network: {},
  my_actions: ['discover', 'manage'],
};
const disabledSource: Source = { ...source, lifecycle: 'disabled' };
const impactPath = '/sources/' + source.id + '/impact';
const disablePath = '/sources/' + source.id + '/disable';
const digestA = '0123456789abcdef';
const digestB = 'fedcba9876543210';
const emptyA: Impact = { blocked: false, impact_digest: digestA, items: [], total: 0, truncated: false };
const emptyAfterConflict: Impact = { ...emptyA };
const emptyAfterRecheck: Impact = { ...emptyA };
const blockedB: Impact = {
  blocked: true,
  impact_digest: digestB,
  items: [
    { id: '22222222-2222-4222-8222-222222222222', name: '合成库存表', kind: 'dataset', effect: 'blocked', depth: 1 },
    { id: null, name: null, kind: 'action', effect: 'blocked', depth: 1 },
  ],
  total: 2,
  truncated: false,
};
const changedMessage = '影响清单已变化，请重新确认。';
const checkingMessage = '当前未发现阻断依赖。服务器执行前会再核对。';
const blockedMessage = '当前存在阻断依赖，不能执行。';

function conflict(details: unknown): ApiError {
  return new ApiError({ status: 409, code: 'impact_changed', message: '合成清单版本已变化', details });
}

function show(options: { reducedMotion?: true } = {}) {
  const onChanged = vi.fn();
  const onDeleted = vi.fn();
  const panel = <SourceMutations source={source} onChanged={onChanged} onDeleted={onDeleted} />;
  render(options.reducedMotion ? <ConfigProvider theme={{ token: { motion: false } }}>{panel}</ConfigProvider> : panel);
  return { onChanged, onDeleted };
}

function dialog(): HTMLElement {
  return screen.getByRole('dialog', { name: '停用数据源影响确认' });
}

function confirmButton(container = dialog()): HTMLButtonElement {
  return within(container).getByRole('button', { name: /^(?:loading )?确认停用$/ }) as HTMLButtonElement;
}

async function inspect(blocked = false): Promise<HTMLElement> {
  fireEvent.click(screen.getByRole('button', { name: /^停\s*用$/ }));
  const current = await screen.findByRole('dialog', { name: '停用数据源影响确认' });
  await within(current).findByText(blocked ? blockedMessage : checkingMessage);
  await waitFor(() => expect(confirmButton(current).disabled).toBe(blocked));
  return current;
}

function expectOnly(...calls: unknown[][]): void {
  expect(mocks.request.mock.calls).toEqual(calls);
  expect(mocks.network).not.toHaveBeenCalled();
}

async function back(): Promise<void> {
  fireEvent.click(within(dialog()).getByRole('button', { name: /^返\s*回$/ }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: '停用数据源影响确认' })).toBeNull());
}

beforeEach(() => {
  mocks.request.mockReset().mockRejectedValue(new Error('未登记的合成请求'));
  mocks.network.mockReset().mockRejectedValue(new Error('组件测试禁止真实网络'));
  mocks.unsaved.mockReset();
  vi.stubGlobal('fetch', mocks.network);
  vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
    matches: false, media, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  vi.stubGlobal('ResizeObserver', class {
    observe = vi.fn();
    unobserve = vi.fn();
    disconnect = vi.fn();
  });
});

afterEach(() => {
  expect(mocks.network).not.toHaveBeenCalled();
  cleanup();
  vi.unstubAllGlobals();
});

describe('source disable impact confirmation', () => {
  it('requires a click and sends the original empty digest', async () => {
    mocks.request.mockResolvedValueOnce(emptyA).mockResolvedValueOnce(disabledSource);
    const callbacks = show();
    expectOnly();
    const current = await inspect();
    expectOnly(['GET', impactPath]);
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    fireEvent.click(confirmButton(current));
    await waitFor(() => expect(callbacks.onChanged).toHaveBeenCalledTimes(1));
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expect(screen.queryByText(changedMessage)).toBeNull();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
    cleanup();
    mocks.request.mockReset().mockRejectedValue(new Error('未登记的合成请求'));
    mocks.request.mockResolvedValueOnce(emptyA).mockResolvedValueOnce(disabledSource);
    const local = show();
    local.onChanged.mockImplementationOnce(() => { throw conflict(blockedB); });
    const next = await inspect();
    fireEvent.click(confirmButton(next));
    await waitFor(() => expect(local.onChanged).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(changedMessage)).toBeNull();
    expect(screen.queryByText(/合成库存表/)).toBeNull();
    expect(local.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
  });

  it('refreshes a blocked conflict from the returned details only', async () => {
    mocks.request.mockResolvedValueOnce(emptyA).mockRejectedValueOnce(conflict(blockedB));
    const callbacks = show();
    const current = await inspect();
    fireEvent.click(confirmButton(current));
    await within(current).findByText(changedMessage);
    await within(current).findByText(blockedMessage);
    expect(within(current).getByText(/合成库存表/)).toBeTruthy();
    expect(within(current).getByText(/受保护依赖/)).toBeTruthy();
    expect(within(current).queryAllByRole('link')).toHaveLength(0);
    expect(confirmButton(current).disabled).toBe(true);
    expect(within(current).getByRole('button', { name: '重新检查当前影响' })).toBeTruthy();
    fireEvent.click(confirmButton(current));
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
  });

  it('keeps an empty conflict read-only until another manual check', async () => {
    mocks.request
      .mockResolvedValueOnce(emptyA)
      .mockRejectedValueOnce(conflict(emptyAfterConflict))
      .mockResolvedValueOnce(emptyAfterRecheck)
      .mockResolvedValueOnce(disabledSource);
    const callbacks = show();
    const current = await inspect();
    fireEvent.click(confirmButton(current));
    await within(current).findByText(changedMessage);
    expect(confirmButton(current).disabled).toBe(true);
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
    fireEvent.click(within(current).getByRole('button', { name: '重新检查当前影响' }));
    await waitFor(() => expect(confirmButton(current).disabled).toBe(false));
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(within(current).queryByText(changedMessage)).toBeNull();
    expectOnly(
      ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }], ['GET', impactPath],
    );
    fireEvent.click(confirmButton(current));
    await waitFor(() => expect(callbacks.onChanged).toHaveBeenCalledTimes(1));
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(
      ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }],
      ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }],
    );
  });

  it('does not submit blocked or incomplete manual rechecks', async () => {
    const incomplete = { blocked: false, impact_digest: digestA, items: [] };
    for (const next of [blockedB, incomplete]) {
      mocks.request.mockReset().mockRejectedValue(new Error('未登记的合成请求'));
      mocks.request
        .mockResolvedValueOnce(emptyA)
        .mockRejectedValueOnce(conflict(emptyAfterConflict))
        .mockResolvedValueOnce(next)
        .mockResolvedValueOnce(emptyAfterRecheck)
        .mockResolvedValueOnce(disabledSource);
      const callbacks = show({ reducedMotion: true });
      let current = await inspect();
      fireEvent.click(confirmButton(current));
      await within(current).findByText(changedMessage);
      fireEvent.click(within(current).getByRole('button', { name: '重新检查当前影响' }));
      await waitFor(() => expect(mocks.request).toHaveBeenCalledTimes(3));
      if (next === blockedB) await within(current).findByText(blockedMessage);
      else await within(current).findByRole('button', { name: '重新检查当前影响' });
      await waitFor(() => expect(confirmButton(current).disabled).toBe(true));
      fireEvent.click(confirmButton(current));
      expect(callbacks.onChanged).not.toHaveBeenCalled();
      expectOnly(
        ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }], ['GET', impactPath],
      );
      await back();
      current = await inspect();
      expect(callbacks.onChanged).not.toHaveBeenCalled();
      expectOnly(
        ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }],
        ['GET', impactPath], ['GET', impactPath],
      );
      fireEvent.click(confirmButton(current));
      await waitFor(() => expect(callbacks.onChanged).toHaveBeenCalledTimes(1));
      expect(callbacks.onDeleted).not.toHaveBeenCalled();
      expectOnly(
        ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }],
        ['GET', impactPath], ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }],
      );
      cleanup();
    }
  });

  it('preserves blocking on the first inspected list', async () => {
    mocks.request.mockResolvedValueOnce(blockedB);
    const callbacks = show();
    const current = await inspect(true);
    expect(within(current).getByText(/受保护依赖/)).toBeTruthy();
    expect(within(current).queryByText(changedMessage)).toBeNull();
    fireEvent.click(confirmButton(current));
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath]);
  });

  it('returns before confirmation without submitting', async () => {
    mocks.request.mockResolvedValueOnce(emptyA);
    const callbacks = show({ reducedMotion: true });
    await inspect();
    await back();
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath]);
  });

  it('checks afresh only when a changed dialog is reopened', async () => {
    mocks.request
      .mockResolvedValueOnce(emptyA)
      .mockRejectedValueOnce(conflict(blockedB))
      .mockResolvedValueOnce(emptyAfterRecheck);
    const callbacks = show({ reducedMotion: true });
    const current = await inspect();
    fireEvent.click(confirmButton(current));
    await within(current).findByText(changedMessage);
    await back();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
    const reopened = await inspect();
    expect(within(reopened).queryByText(changedMessage)).toBeNull();
    expect(within(reopened).queryByText(/合成库存表/)).toBeNull();
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(
      ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }], ['GET', impactPath],
    );
  });

  const incompleteDetails: [string, unknown][] = [
    ['missing', undefined],
    ['summary', { blocked: true, impact_digest: digestB, items: [] }],
    ['item', {
      blocked: true, impact_digest: digestB, total: 1, truncated: false,
      items: [{ kind: 'dataset' }],
    }],
  ];
  it.each(incompleteDetails)('requires manual review for incomplete details: %s', async (_name, details) => {
    mocks.request.mockResolvedValueOnce(emptyA).mockRejectedValueOnce(conflict(details));
    const callbacks = show();
    const current = await inspect();
    fireEvent.click(confirmButton(current));
    await within(current).findByRole('button', { name: '重新检查当前影响' });
    expect(confirmButton(current).disabled).toBe(true);
    expect(within(current).queryByText(changedMessage)).toBeNull();
    expect(within(current).queryByText(/合成库存表/)).toBeNull();
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
  });

  it.each([
    [409, 'source_in_use'],
    [503, 'engine_unavailable'],
  ] as const)('preserves manual review for another error: %s %s', async (status, code) => {
    mocks.request.mockResolvedValueOnce(emptyA).mockRejectedValueOnce(new ApiError({
      status, code, message: '合成服务拒绝', details: blockedB,
    }));
    const callbacks = show();
    const current = await inspect();
    fireEvent.click(confirmButton(current));
    await within(current).findByRole('button', { name: '重新检查当前影响' });
    expect(within(current).getByText(code)).toBeTruthy();
    expect(confirmButton(current).disabled).toBe(true);
    expect(within(current).queryByText(changedMessage)).toBeNull();
    expect(within(current).queryByText(/合成库存表/)).toBeNull();
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
    if (status === 503) {
      cleanup();
      mocks.request.mockReset().mockRejectedValue(new Error('未登记的合成请求'));
      mocks.request.mockResolvedValueOnce(emptyA).mockRejectedValueOnce(new ApiError({
        status, code: 'impact_changed', message: '合成状态与错误码不匹配', details: blockedB,
      }));
      const nextCallbacks = show();
      const next = await inspect();
      fireEvent.click(confirmButton(next));
      await within(next).findByRole('button', { name: '重新检查当前影响' });
      expect(within(next).getByText('impact_changed')).toBeTruthy();
      expect(confirmButton(next).disabled).toBe(true);
      expect(within(next).queryByText(changedMessage)).toBeNull();
      expect(within(next).queryByText(/合成库存表/)).toBeNull();
      expect(nextCallbacks.onChanged).not.toHaveBeenCalled();
      expect(nextCallbacks.onDeleted).not.toHaveBeenCalled();
      expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
    }
  });

  it('does not duplicate a pending explicit confirmation', async () => {
    let rejectPost: (reason: unknown) => void = vi.fn();
    const pending = new Promise<Source>((_resolve, reject) => { rejectPost = reject; });
    mocks.request.mockResolvedValueOnce(emptyA).mockReturnValueOnce(pending);
    const callbacks = show();
    const current = await inspect();
    const originalButton = confirmButton(current);
    fireEvent.click(originalButton);
    fireEvent.click(originalButton);
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
    await act(async () => {
      rejectPost(conflict(blockedB));
      await pending.catch(() => undefined);
    });
    await within(current).findByText(changedMessage);
    expect(confirmButton(current).disabled).toBe(true);
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }]);
  });

  it('keeps an inspection error on the original manual retry path', async () => {
    mocks.request
      .mockRejectedValueOnce(new ApiError({ status: 503, code: 'engine_unavailable', message: '合成服务暂不可用' }))
      .mockResolvedValueOnce(emptyA)
      .mockResolvedValueOnce(disabledSource);
    const callbacks = show();
    fireEvent.click(screen.getByRole('button', { name: /^停\s*用$/ }));
    const current = await screen.findByRole('dialog', { name: '停用数据源影响确认' });
    const retry = await within(current).findByRole('button', { name: '重新检查当前影响' });
    expect(confirmButton(current).disabled).toBe(true);
    expectOnly(['GET', impactPath]);
    fireEvent.click(retry);
    await within(current).findByText(checkingMessage);
    await waitFor(() => expect(confirmButton(current).disabled).toBe(false));
    expect(callbacks.onChanged).not.toHaveBeenCalled();
    expectOnly(['GET', impactPath], ['GET', impactPath]);
    fireEvent.click(confirmButton(current));
    await waitFor(() => expect(callbacks.onChanged).toHaveBeenCalledTimes(1));
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expectOnly(
      ['GET', impactPath], ['GET', impactPath], ['POST', disablePath, { body: { impact_digest: digestA } }],
    );
  });
});
