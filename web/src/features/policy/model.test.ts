import { describe, expect, it } from 'vitest';
import { applicableActions, closeActions, grantRows, lockedAction, parseColumnRules, parseCondition, roleFeatures } from './model';
import { parseValues } from './Attributes';

describe('P108 policy page contracts', () => {
  it('does not treat manage as query, and export implies only query/discover', () => {
    expect(closeActions(['manage'])).toEqual(['manage', 'discover']);
    expect(new Set(closeActions(['export']))).toEqual(new Set(['export', 'query', 'discover']));
    expect(lockedAction('query', ['export', 'query', 'discover'])).toBe(true);
    expect(applicableActions('source')).not.toContain('query');
    expect(applicableActions('action')).toContain('write');
  });
  it('validates condition size, depth, match nodes and column rules', () => {
    const cond = { col: 'region', op: 'eq', value: 'east' };
    expect(parseCondition(JSON.stringify({ all: [cond, { not: cond }] }))).toMatchObject({ nodes: 4, depth: 3, inherit: 0 });
    let deep: object = cond;
    for (let index = 0; index < 8; index++) deep = { not: deep };
    expect(() => parseCondition(JSON.stringify(deep))).toThrow();
    const inherited = { inherit_object: { object: 'equipment', match: 'identity', columns: ['code'] } };
    expect(() => parseCondition(JSON.stringify({ all: [inherited, inherited, inherited] }))).toThrow();
    expect(() => parseCondition('{"all":[]}')).toThrow();
    expect(parseColumnRules('{"phone":"mask"}')).toEqual({ phone: 'mask' });
    expect(() => parseColumnRules('{"phone":"masked"}')).toThrow();
  });
  it('retains real version and never treats external role as an editable feature grant', () => {
    const id = '00000000-0000-4000-8000-000000000001';
    expect(grantRows({ items: [{ id, version: 7, subject: { type: 'role', ref: 'admin' }, resource: { type: 'dataset', ref: id }, actions: ['query'] }], total: 1 }).items[0]?.version).toBe(7);
    expect(roleFeatures({ items: [{ role_key: 'external', editable: true }, { role_key: 'owner', editable: false }] })).toEqual([
      { role_key: 'owner', role_name: '', editable: false, dangling: false, member_count: 0, features: [] },
    ]);
    expect(parseValues('["east"]', 'string', false)).toEqual(['east']);
    expect(() => parseValues('["east","west"]', 'string', false)).toThrow();
    expect(() => parseValues('["1"]', 'number', false)).toThrow();
  });
});
