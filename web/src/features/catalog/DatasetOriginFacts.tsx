import { Descriptions } from 'antd';
import type { ReactElement } from 'react';
import type { components } from '../../api/schema';
import { businessTime } from '../../shared/format';
import { validId } from '../tasks/workModel';

type DatasetDetail = components['schemas']['DatasetDetail'];

function validInstant(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const parts = /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.exec(value);
  if (parts === null || parts[0] !== value) return false;
  const day = parts[1];
  const midnight = Date.parse(day + 'T00:00:00Z');
  return Number.isFinite(midnight) && Number.isFinite(Date.parse(value)) && new Date(midnight).toISOString().slice(0, 10) === day;
}

function loadedTime(value: unknown, timezone: unknown): ReactElement | string {
  if (!validInstant(value)) return '本次未提供有效落地时间';
  if (typeof timezone !== 'string' || !timezone.trim()) return '业务时区不可用，无法显示落地时间';
  const minute = businessTime(value, timezone);
  const second = businessTime(value, timezone, true);
  if (minute === '—' || second === '—') return '业务时区不可用，无法显示落地时间';
  return <span title={second + '（业务时区 ' + timezone + '）'}>{minute}</span>;
}

function storageName(dataset: DatasetDetail): string {
  if (dataset.kind === 'lake') {
    if (dataset.storage === 'file_snapshot') return '文件快照';
    if (dataset.storage === 'ducklake') return 'DuckLake';
  } else if ((dataset.kind === 'federated' || dataset.kind === 'api') && dataset.storage === null) {
    return '不适用（非湖表）';
  }
  return '本次未提供有效存储方式';
}

// These are already-authorized detail fields, not inferred lineage or a new lookup.
export function DatasetOriginFacts({ dataset, timezone }: { dataset: DatasetDetail; timezone: string }): ReactElement {
  const source = dataset.source;
  const sourceName = source !== null && typeof source === 'object' &&
    typeof source.id === 'string' && source.id.length === 36 && validId(source.id) &&
    typeof source.key === 'string' && source.key.trim() &&
    typeof source.name === 'string' && source.name.trim() &&
    (source.lifecycle === 'draft' || source.lifecycle === 'enabled' || source.lifecycle === 'disabled')
    ? source.name : '本次未提供来源';
  const kind = dataset.kind === 'federated' ? '直连数据集' : dataset.kind === 'lake' ? '湖表' : dataset.kind === 'api' ? '接口数据集' : '本次未提供有效分类';
  const space = typeof dataset.space === 'string' && dataset.space.trim() ? dataset.space : '本次未提供空间';
  const stale = dataset.freshness?.stale;
  return <section aria-label="来源与新鲜度（当前返回）">
    <Descriptions title="来源与新鲜度（当前返回）" column={1} bordered items={[
      { key: 'category', label: '分类', children: kind },
      { key: 'storage', label: '存储方式', children: storageName(dataset) },
      { key: 'space', label: '所属空间', children: space },
      { key: 'source', label: '所属数据源', children: sourceName },
      { key: 'loaded', label: '最近落地', children: loadedTime(dataset.freshness?.last_loaded_at, timezone) },
      { key: 'freshness', label: '新鲜度标记', children: stale === true ? '服务端标记过旧' : stale === false ? '服务端未标记过旧' : '本次未提供新鲜度标记' },
    ]} />
  </section>;
}
