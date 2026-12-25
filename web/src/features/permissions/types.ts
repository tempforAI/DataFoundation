// These two P108 response models are dynamic maps in generated OpenAPI.
// Project only the explicit public/self fields from the actual router.
export type DatasetPermission = { id: string; full_name: string; label: string; actions: string[] };
export type AttributeValue = { key: string; label: string; values: unknown[] };
export type Permissions = {
  features: string[];
  attributes: AttributeValue[];
  datasets: { items: DatasetPermission[]; total: number };
};
export type VisibleColumn = { name: string; rule: 'visible' | 'mask' };
export type SelfExplain = { rows_text: string; columns: VisibleColumn[] };
export type FeatureCatalogItem = { key: string; name: string; covers: string; phase: string };

export function object(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}
export function text(value: unknown): string { return typeof value === 'string' ? value : ''; }
export function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}
export function array(value: unknown): unknown[] { return Array.isArray(value) ? value as unknown[] : []; }
export function integer(value: unknown): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0;
}
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const validId = (value: string): boolean => UUID.test(value);

export function permissions(value: unknown): Permissions {
  const raw = object(value);
  const datasets = object(raw.datasets);
  const source = array(datasets.items);
  const items = source.map(object).map((item) => ({
    id: text(item.id), full_name: text(item.full_name), label: text(item.label), actions: strings(item.actions),
  })).filter((item) => validId(item.id) && Boolean(item.full_name) && item.actions.includes('discover'));
  return {
    features: strings(raw.features),
    attributes: array(raw.attributes).map(object).map((v) => ({
      key: text(v.key), label: text(v.label), values: array(v.values),
    })).filter((a) => Boolean(a.key)),
    datasets: { items, total: items.length === source.length ? integer(datasets.total) : items.length },
  };
}

export function selfExplain(value: unknown): SelfExplain {
  const raw = object(value);
  const columns: VisibleColumn[] = [];
  for (const item of array(raw.columns).map(object)) {
    if (typeof item.name !== 'string' || (item.rule !== 'visible' && item.rule !== 'mask')) continue;
    columns.push({ name: item.name, rule: item.rule });
  }
  return { rows_text: text(raw.rows_text), columns };
}

export function featureCatalog(value: unknown): FeatureCatalogItem[] {
  return array(object(value).items).map(object).map((entry) => ({
    key: text(entry.key), name: text(entry.name), covers: text(entry.covers), phase: text(entry.phase),
  })).filter((entry) => Boolean(entry.key && entry.name));
}

export const ACTION_LABELS: Record<string, string> = {
  discover: '看目录', query: '查询', export: '导出', write: '写', manage: '管理',
};
