import { describe, expect, it } from 'vitest';
import { permissions, selfExplain } from './types';

describe('self permission response projection', () => {
  it('fails closed on undiscoverable resource and hidden column responses', () => {
    const result = permissions({
      features: ['df.catalog.view'], attributes: [], datasets: {
        items: [
          { id: '00000000-0000-4000-8000-000000000001', full_name: 'raw.orders', actions: ['discover', 'query'] },
          { id: '00000000-0000-4000-8000-000000000002', full_name: 'raw.secret', actions: [] },
        ], total: 2,
      },
    });
    expect(result.datasets.items.map((entry) => entry.full_name)).toEqual(['raw.orders']);
    const detail = selfExplain({ rows_text: '按授权范围过滤', columns: [
      { name: 'code', rule: 'visible' }, { name: 'phone', rule: 'mask' }, { name: 'secret', rule: 'hidden' },
    ], hidden_count: 1 });
    expect(detail).toEqual({ rows_text: '按授权范围过滤', columns: [{ name: 'code', rule: 'visible' }, { name: 'phone', rule: 'mask' }] });
  });
});
