import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StatusLines } from './StatusLines';
import type { Source } from './types';

const checkedAt = '2026-12-24T00:00:00Z';
const read = vi.fn();
const base: Source = {
  id: '00000000-0000-4000-8000-000000000001',
  key: 'display_fixture', name: '合成状态源', type: 'postgresql', description: '',
  config: {}, config_redacted: false, credentials: {}, allow_actions: false,
  max_concurrency: 2, query_timeout_seconds: 30, lifecycle: 'draft',
  connectivity: {
    status: 'unknown', category: '', checked_at: null,
    config_version_tested: null, needs_retest: true,
  },
  discovery: { status: 'never', discovered_at: null, last_seq: null, truncated: false },
  config_version: 1,
  owner: { id: '00000000-0000-4000-8000-000000000002', name: '合成负责人' },
  created_at: checkedAt, updated_at: checkedAt, network: {}, my_actions: [],
};

// Invalid and missing metadata below are read-only returned-projection fixtures.
function projected(
  sourcePatch: Record<string, unknown> = {},
  connectivityPatch: Record<string, unknown> = {},
): Source {
  return {
    ...base, ...sourcePatch,
    connectivity: { ...base.connectivity, ...connectivityPatch },
  } as unknown as Source;
}

function history(status: 'ok' | 'failed' = 'ok'): Source {
  return projected({ config_version: 3 }, {
    status, category: status === 'ok' ? 'ok' : 'unknown', checked_at: checkedAt,
    config_version_tested: 2, needs_retest: true,
  });
}

function without(record: Record<string, unknown>, key: string): Record<string, unknown> {
  return Object.fromEntries(Object.entries(record).filter(([name]) => name !== key));
}

function historyText(status: 'ok' | 'failed', tested = 2, current = 3): string {
  return `上次记录：${status === 'ok' ? '通过' : '失败'}（配置版本 ${tested}）；当前版本 ${current}。配置已改，需重新测试。`;
}

function noHistory(): void {
  expect(screen.queryByText(/上次记录|配置已改|需重新测试/)).toBeNull();
}

function tags(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('.ant-tag'), (tag) => tag.textContent ?? '');
}

beforeEach(() => {
  read.mockReset();
  vi.stubGlobal('fetch', read);
});
afterEach(() => {
  expect(read).not.toHaveBeenCalled();
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.queryByRole('textbox')).toBeNull();
  expect(screen.queryByRole('combobox')).toBeNull();
  cleanup();
  vi.unstubAllGlobals();
});

describe('source recorded status history', () => {
  it('distinguishes an explicitly never-tested initial projection', () => {
    const view = render(<StatusLines source={base} />);
    expect(tags(view.container)).toEqual(['启用：草稿', '连通：未测试', '发现：未发现']);
    noHistory();
  });

  it.each(['ok', 'failed'] as const)('preserves the actual older %s record', (status) => {
    const view = render(<StatusLines source={history(status)} />);
    expect(tags(view.container)).toEqual(['启用：草稿', '连通：待重测', '发现：未发现']);
    expect(screen.getByText(historyText(status))).toBeTruthy();
    expect(screen.queryByText(status === 'ok' ? '连通：通过' : '连通：失败')).toBeNull();
    expect(screen.queryByText(historyText(status === 'ok' ? 'failed' : 'ok'))).toBeNull();
  });

  it('accepts returned offset and fractional RFC3339 evidence', () => {
    for (const value of ['2026-12-24T08:00:00+08:00', '2026-12-24T00:00:00.123456Z']) {
      const current = history();
      const view = render(<StatusLines source={{
        ...current, connectivity: { ...current.connectivity, checked_at: value },
      }} />);
      expect(screen.getByText('连通：待重测')).toBeTruthy();
      expect(screen.getByText(historyText('ok'))).toBeTruthy();
      view.unmount();
    }
  });

  it.each(['ok', 'failed'] as const)('keeps a same-version current %s record current', (status) => {
    const current = history(status);
    const view = render(<StatusLines source={{
      ...current, config_version: 2,
      connectivity: { ...current.connectivity, needs_retest: false },
    }} />);
    expect(tags(view.container)).toEqual([
      '启用：草稿', status === 'ok' ? '连通：通过' : '连通：失败', '发现：未发现',
    ]);
    noHistory();
  });

  it('does not infer history from conflicting versions or flags', () => {
    const cases = [
      { tested: 3, current: 3, needs: true, status: 'ok' as const, badge: '连通：待重测' },
      { tested: 4, current: 3, needs: true, status: 'ok' as const, badge: '连通：待重测' },
      { tested: 2, current: 3, needs: false, status: 'ok' as const, badge: '连通：通过' },
      { tested: 2, current: 3, needs: false, status: 'failed' as const, badge: '连通：失败' },
    ];
    for (const value of cases) {
      const view = render(<StatusLines source={projected({ config_version: value.current }, {
        status: value.status, checked_at: checkedAt,
        config_version_tested: value.tested, needs_retest: value.needs,
      })} />);
      expect(screen.getByText(value.badge)).toBeTruthy();
      noHistory();
      view.unmount();
    }
  });

  it('does not infer a past result when evidence keys are absent', () => {
    const current = history();
    const cases = [
      { value: without({ ...current }, 'config_version'), badge: '连通：待重测' },
      ...['config_version_tested', 'checked_at', 'needs_retest'].map((key) => ({
        value: { ...current, connectivity: without({ ...current.connectivity }, key) },
        badge: key === 'needs_retest' ? '连通：通过' : '连通：待重测',
      })),
    ];
    for (const value of cases) {
      const view = render(<StatusLines source={value.value as unknown as Source} />);
      expect(screen.getByText(value.badge)).toBeTruthy();
      noHistory();
      view.unmount();
    }
  });

  it('requires positive safe returned integers for both versions', () => {
    for (const value of [0, -1, 1.5, 9_007_199_254_740_992, null, '3']) {
      for (const field of ['current', 'tested']) {
        const view = render(<StatusLines source={projected(
          { config_version: field === 'current' ? value : 3 },
          {
            status: 'ok', checked_at: checkedAt, needs_retest: true,
            config_version_tested: field === 'tested' ? value : 2,
          },
        )} />);
        expect(screen.getByText('连通：待重测')).toBeTruthy();
        noHistory();
        view.unmount();
      }
    }
  });

  it('requires known valid zoned calendar evidence for history', () => {
    const values = [
      null, undefined, '', '2026-12-24', 'not-a-date',
      '2026-02-30T00:00:00Z', '2026-12-24T00:00:00Z ', '2026-12-24T00:00:00Z\n',
    ];
    for (const value of values) {
      const current = history();
      const view = render(<StatusLines source={{
        ...current, connectivity: { ...current.connectivity, checked_at: value },
      } as unknown as Source} />);
      expect(screen.getByText('连通：待重测')).toBeTruthy();
      noHistory();
      view.unmount();
    }
  });

  it('never turns an unknown status into a previous pass or failure', () => {
    for (const evidence of [
      { config_version_tested: 2, checked_at: checkedAt },
      { config_version_tested: null, checked_at: checkedAt },
      { config_version_tested: 2, checked_at: null },
    ]) {
      const view = render(<StatusLines source={projected({ config_version: 3 }, {
        status: 'unknown', needs_retest: true, ...evidence,
      })} />);
      expect(screen.getByText('连通：待重测')).toBeTruthy();
      noHistory();
      view.unmount();
    }
  });

  it('does not replace explicit initial nulls with missing or invalid values', () => {
    const cases = [
      { ...base, connectivity: without({ ...base.connectivity }, 'config_version_tested') },
      { ...base, connectivity: without({ ...base.connectivity }, 'checked_at') },
      { ...base, config_version: 0 },
    ];
    for (const value of cases) {
      const view = render(<StatusLines source={value as unknown as Source} />);
      expect(screen.getByText('连通：待重测')).toBeTruthy();
      noHistory();
      view.unmount();
    }
  });

  it.each([
    { name: 'draft and never', lifecycle: 'draft', status: 'never', truncated: false, enabled: '草稿', discovery: '未发现' },
    { name: 'enabled and succeeded', lifecycle: 'enabled', status: 'succeeded', truncated: true, enabled: '已启用', discovery: '已发现' },
    { name: 'disabled and stale', lifecycle: 'disabled', status: 'stale', truncated: false, enabled: '已停用', discovery: '结构过旧' },
  ] as const)('keeps independent lifecycle and discovery: $name', (value) => {
    const previous = history('failed');
    const view = render(<StatusLines source={{
      ...previous, lifecycle: value.lifecycle,
      discovery: {
        status: value.status, truncated: value.truncated,
        discovered_at: value.status === 'never' ? null : checkedAt,
        last_seq: value.status === 'never' ? null : 2,
      },
    }} />);
    expect(tags(view.container)).toEqual([
      `启用：${value.enabled}`, '连通：待重测', `发现：${value.discovery}`,
    ]);
    expect(screen.getByText(historyText('failed'))).toBeTruthy();
  });

  it('removes stale wording when the mounted projection changes', () => {
    const view = render(<StatusLines source={history()} />);
    expect(screen.getByText(historyText('ok'))).toBeTruthy();
    view.rerender(<StatusLines source={projected({ config_version: 4 }, {
      status: 'failed', checked_at: checkedAt, config_version_tested: 3, needs_retest: true,
    })} />);
    expect(screen.queryByText(historyText('ok'))).toBeNull();
    expect(screen.getByText(historyText('failed', 3, 4))).toBeTruthy();
    view.rerender(<StatusLines source={base} />);
    expect(screen.getByText('连通：未测试')).toBeTruthy();
    noHistory();
    view.rerender(<StatusLines source={projected({ config_version: 4 }, {
      status: 'ok', checked_at: checkedAt, config_version_tested: 4, needs_retest: false,
    })} />);
    expect(screen.getByText('连通：通过')).toBeTruthy();
    noHistory();
  });

  it('keeps two concurrently displayed source projections separate', () => {
    render(<>
      <section aria-label="合成初始源"><StatusLines source={base} /></section>
      <section aria-label="合成历史源"><StatusLines source={{
        ...history('failed'), id: '00000000-0000-4000-8000-000000000003', key: 'history_fixture', name: '合成历史源',
      }} /></section>
    </>);
    const first = within(screen.getByRole('region', { name: '合成初始源' }));
    const previous = within(screen.getByRole('region', { name: '合成历史源' }));
    expect(first.getByText('连通：未测试')).toBeTruthy();
    expect(first.queryByText(/上次记录|配置已改/)).toBeNull();
    expect(previous.getByText('连通：待重测')).toBeTruthy();
    expect(previous.getByText(historyText('failed'))).toBeTruthy();
  });
});
