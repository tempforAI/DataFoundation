import { describe, expect, it } from 'vitest';

import { draftKey, saveDraft, takeDraft } from './draftStore';

describe('draftStore', () => {
  it('按租户、用户、编辑器分键;取回即删', () => {
    expect(draftKey('t1', 'u1', 'sql')).toBe('df.draft.t1.u1.sql');
    saveDraft('t1', 'u1', 'sql', 'select 1');
    expect(takeDraft('t1', 'u2', 'sql')).toBeNull();
    expect(takeDraft('t1', 'u1', 'sql')).toBe('select 1');
    expect(takeDraft('t1', 'u1', 'sql')).toBeNull();
  });
});
