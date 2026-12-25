import type { components } from '../../api/schema';
import { array, integer, object, strings, text, validId } from '../permissions/types';

export type GrantInput = components['schemas']['GrantInput'];
export type GrantRow = GrantInput & { id: string; version: number; status: string; updated_at: string };
export const SUBJECTS = [
  { value: 'role', label: '角色' }, { value: 'department', label: '部门' },
  { value: 'department_tree', label: '部门及下级' }, { value: 'member', label: '成员' },
  { value: 'everyone', label: '全员' },
];
export const RESOURCES = [
  { value: 'dataset', label: '数据集' }, { value: 'source', label: '数据源' },
  { value: 'space', label: '空间' }, { value: 'action', label: '动作' }, { value: 'all', label: '全部' },
];
export const CHANNELS = [
  { value: 'web', label: '页面' }, { value: 'sql', label: 'SQL 控制台' },
  { value: 'agent', label: '智能体' }, { value: 'dashboard', label: '面板' },
];
export const STATUS_LABELS: Record<string, string> = {
  active: '生效', pending: '未生效', expired: '已过期', dangling: '悬空',
};
const RESOURCE_ACTIONS: Record<string, string[]> = {
  all: ['discover', 'query', 'export', 'write', 'manage'],
  space: ['discover', 'query', 'export', 'write', 'manage'],
  dataset: ['discover', 'query', 'export', 'write', 'manage'],
  source: ['discover', 'manage'],
  action: ['discover', 'write', 'manage'],
  metric: ['discover', 'query', 'manage'],
  dashboard: ['discover', 'query', 'export', 'manage'],
  data_api: ['discover', 'query', 'manage'],
};
export const applicableActions = (resource: string): string[] => RESOURCE_ACTIONS[resource] ?? [];
export function closeActions(input: string[]): string[] {
  const result = new Set(input);
  if (result.has('export')) result.add('query');
  if (result.size) result.add('discover');
  return [...result];
}
export function lockedAction(action: string, actions: string[]): boolean {
  return (action === 'query' && actions.includes('export'))
    || (action === 'discover' && actions.some((item) => item !== 'discover'));
}
type Ref = components['schemas']['Ref'];
function ref(value: unknown): Ref {
  const raw = object(value);
  return { type: text(raw.type), ref: typeof raw.ref === 'string' ? raw.ref : null };
}
export function grantRows(value: unknown): { items: GrantRow[]; total: number } {
  const raw = object(value);
  const items: GrantRow[] = [];
  for (const item of array(raw.items).map(object)) {
    const id = text(item.id);
    const version = integer(item.version);
    if (!validId(id) || !version) continue;
    const columns = object(item.column_rules);
    items.push({
      id, version, status: text(item.status), updated_at: text(item.updated_at),
      subject: ref(item.subject), resource: ref(item.resource), actions: strings(item.actions),
      row_filter: item.row_filter == null ? null : object(item.row_filter),
      column_default: text(item.column_default) || 'by_sensitivity',
      column_rules: Object.fromEntries(Object.entries(columns).filter(([, rule]) => typeof rule === 'string')) as Record<string, string>,
      channels: item.channels == null ? null : strings(item.channels),
      valid_from: text(item.valid_from) || null, valid_until: text(item.valid_until) || null,
      note: text(item.note),
    });
  }
  return { items, total: integer(raw.total) };
}

export type ConditionSummary = { nodes: number; depth: number; inherit: number; value: Record<string, unknown> | null };
export function parseCondition(input: string): ConditionSummary {
  if (!input.trim()) return { nodes: 0, depth: 0, inherit: 0, value: null };
  if (input.length > 50_000) throw new Error('条件文本过长');
  const value: unknown = JSON.parse(input);
  const counts = { nodes: 0, depth: 0, inherit: 0 };
  function visit(node: unknown, depth: number): void {
    if (depth > 6 || typeof node !== 'object' || node === null || Array.isArray(node)) throw new Error('条件深度或结构不合法');
    counts.nodes++;
    counts.depth = Math.max(counts.depth, depth);
    if (counts.nodes > 50) throw new Error('最多 50 个条件节点');
    const raw = object(node);
    const keys = Object.keys(raw);
    if (keys.length === 1 && (keys[0] === 'all' || keys[0] === 'any')) {
      const group = raw[keys[0]];
      if (!Array.isArray(group) || group.length === 0 || group.length > 20) throw new Error('条件组须包含 1–20 个节点');
      group.forEach((child) => visit(child, depth + 1));
    } else if (keys.length === 1 && keys[0] === 'not') visit(raw.not, depth + 1);
    else if (keys.length === 1 && keys[0] === 'inherit_object') {
      counts.inherit++;
      if (counts.inherit > 2) throw new Error('最多 2 个随本体可见节点');
      const inherited = object(raw.inherit_object);
      if (typeof inherited.object !== 'string' || typeof inherited.match !== 'string'
        || !Array.isArray(inherited.columns) || !inherited.columns.every((x) => typeof x === 'string')) throw new Error('随本体可见节点格式有误');
    } else if (typeof raw.col !== 'string' || typeof raw.op !== 'string') throw new Error('条件须指定列与运算符');
  }
  visit(value, 1);
  return { ...counts, value: object(value) };
}
export function parseColumnRules(input: string): Record<string, string> | null {
  if (!input.trim()) return null;
  if (input.length > 50_000) throw new Error('列规则文本过长');
  const value: unknown = JSON.parse(input);
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('列规则必须是对象');
  const entries = Object.entries(object(value));
  if (entries.length > 1000 || entries.some(([key, rule]) => !key || typeof rule !== 'string' || !['visible', 'mask', 'hidden'].includes(rule))) {
    throw new Error('列规则只允许 visible、mask、hidden');
  }
  return Object.fromEntries(entries) as Record<string, string>;
}

export type RoleFeature = { role_key: string; role_name: string; editable: boolean; dangling: boolean; member_count: number; features: string[] };
export function roleFeatures(value: unknown): RoleFeature[] {
  return array(object(value).items).map(object).map((r) => ({
    role_key: text(r.role_key), role_name: text(r.role_name), editable: r.editable === true,
    dangling: r.dangling === true, member_count: integer(r.member_count), features: strings(r.features),
  })).filter((r) => Boolean(r.role_key) && r.role_key !== 'external');
}
