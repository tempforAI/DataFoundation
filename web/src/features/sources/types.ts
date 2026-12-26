import type { components, paths } from '../../api/schema';
export type Source = paths['/api/v1/sources/{id}']['get']['responses'][200]['content']['application/json'];
export type Sources = components['schemas']['SourcesOut'];
export type SourceInput = components['schemas']['SourceIn'];
export type TestResult = components['schemas']['TestOut'];
export type Summary = components['schemas']['SummaryOut'];

export const TYPE_NAMES: Record<string, string> = {
  postgresql: 'PostgreSQL', mysql: 'MySQL', sqlserver: 'SQL Server', http_api: 'HTTP 接口', file: '文件',
};
export const LIFECYCLE_NAMES = { draft: '草稿', enabled: '已启用', disabled: '已停用' } as const;
