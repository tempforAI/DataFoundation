import type { components } from '../../api/schema';
export type Mapping = components['schemas']['MasterSyncOut'];
export type MappingInput = components['schemas']['MasterSyncInput'];
export type Run = components['schemas']['datafoundation__connect__master_sync__routes__RunOut'];
export type Dataset = components['schemas']['DatasetRead'];
export type Detail = components['schemas']['DatasetDetail'];
type Part = components['schemas']['IdentityPartBody'];

export const validId = (id: string): boolean => /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id);
const keyValid = (key: string): boolean => /^[a-z][a-z0-9_]{0,63}$/.test(key);
const propertyValid = (key: string): boolean => /^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(key);
export function fileCandidate(ds: Dataset): boolean {
  return ds.kind === 'lake' && ds.storage === 'file_snapshot' && ds.origin === 'upload' &&
    ds.my_actions.includes('query') && !ds.freshness.stale && !ds.upstream_deleted &&
    ds.required_filters.length === 0 && typeof ds.row_estimate === 'number' &&
    ds.row_estimate >= 0 && ds.row_estimate <= 10000;
}
export function allowedColumns(ds: Detail): string[] {
  return ds.columns.filter(c => {
    const type = c.engine_type.toUpperCase();
    return c.my_rule === 'visible' && !c.removed && !c.is_system && !c.sensitivity_pending &&
      !c.suspected_credential && c.sensitivity !== 'secret' &&
      (/^(VARCHAR|UUID|U?(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT)|DOUBLE|FLOAT|BOOLEAN)$/.test(type) ||
       type.startsWith('DECIMAL('));
  }).map(c => c.name);
}
export type Draft = {
  key: string; name: string; source: string; object: string; mode: 'identity'|'unique_property';
  identity: Part[]; fields: Part[]; batch: number; enabled: boolean;
};
export function editable(mapping: Mapping): boolean {
  return mapping.schedule.type === 'manual' && !mapping.filter &&
    (!mapping.delete_policy || mapping.delete_policy.mode === 'none') &&
    mapping.fields.every(f => typeof f.column === 'string' && !('constant' in f) && !f.transform) &&
    mapping.identity.parts.length <= 3 && mapping.fields.length <= 100;
}
export function initialDraft(mapping?: Mapping): Draft {
  if (!mapping) return {key:'',name:'',source:'',object:'',mode:'identity',
    identity:[{property:'',column:''}],fields:[{property:'',column:''}],batch:500,enabled:false};
  return {key:mapping.key,name:mapping.name,source:mapping.source_dataset_id,
    object:mapping.object_type,mode:mapping.identity.mode,identity:mapping.identity.parts.map(p=>({...p})),
    fields:mapping.fields.map(f=>({property:f.property,column:typeof f.column==='string'?f.column:''})),
    batch:mapping.batch_size,enabled:mapping.enabled};
}
export function inputOf(d: Draft, source: Detail | null, existing?: Mapping): MappingInput | null {
  if (!source || source.id !== d.source || !fileCandidate(source) || !validId(d.source) ||
      !keyValid(d.key) || !d.name.trim() || d.name.length > 50 || !propertyValid(d.object) ||
      !Number.isInteger(d.batch) || d.batch < 1 || d.batch > 500 ||
      !d.identity.length || d.identity.length > 3 || d.fields.length > 100 ||
      d.mode === 'unique_property' && d.identity.length !== 1 ||
      existing && !editable(existing)) return null;
  const columns = new Set(allowedColumns(source));
  const pairs = [...d.identity,...d.fields];
  if (pairs.some(p=>!propertyValid(p.property)||!columns.has(p.column)) ||
      new Set(d.identity.map(p=>p.property)).size !== d.identity.length ||
      new Set(d.fields.map(p=>p.property)).size !== d.fields.length ||
      (source.row_estimate ?? 10001) * new Set(pairs.map(p=>p.column)).size > 100000) return null;
  return { ...(existing ? {owner_id:existing.owner_id} : {key:d.key}),
    name:d.name.trim(),source_dataset_id:d.source,object_type:d.object,identity:{mode:d.mode,parts:d.identity},
    fields:d.fields,filter:'',schedule:{type:'manual'},delete_policy:{mode:'none'},
    batch_size:d.batch,enabled:d.enabled };
}
export const activeRun = (r: Run | null | undefined): boolean => r?.status==='queued' || r?.status==='running';
export function problemsPath(mapping: string, run: Run): string | null {
  return validId(mapping) && validId(run.id) && run.master_sync_id === mapping && run.problems_count > 0
    ? '/api/v1/master-syncs/'+encodeURIComponent(mapping)+'/runs/'+encodeURIComponent(run.id)+'/problems.csv' : null;
}
