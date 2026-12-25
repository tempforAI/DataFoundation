-- 0017_master_sync_schedule.sql: isolated cron tick kind; old workers never claim it.
ALTER TABLE df.df_jobs DROP CONSTRAINT df_jobs_kind_check;
ALTER TABLE df.df_jobs ADD CONSTRAINT df_jobs_kind_check CHECK (kind IN (
    'sync_run','model_run','quality_check','ontology_mirror','lake_maintenance','sync_key_scan',
    'master_sync','master_sync_schedule','source_discovery','source_health','file_ingest','file_snapshot_migrate',
    'action_expire','action_execute','credential_rewrap',                                   -- 08 §8.9 的 14 种
    'export_run','audit_export_run','ai_catalog','ai_api_spec','ai_quality_suggest','ai_embed',               -- 导出与异步智能任务(13 §7.1、10 §6、10 §2.7)
    'subscription_send','audit_anchor','audit_verify','retention_cleanup'));

-- A future tick isn't a master_sync_runs row. Explicit owner-approved activation
-- creates one generation; no old cron definition is backfilled or auto-bound.
CREATE TABLE df.master_sync_schedules (
  tenant_id         uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  master_sync_id    uuid NOT NULL,
  generation        uuid NOT NULL,
  tick_job_id       uuid NOT NULL,
  tick_occurrence   uuid NOT NULL,
  next_fire_at      timestamptz NOT NULL,
  last_processed    uuid,
  due_occurrence    uuid,
  due_at            timestamptz,
  PRIMARY KEY (tenant_id, master_sync_id),
  FOREIGN KEY (tenant_id, master_sync_id)
    REFERENCES df.master_syncs(tenant_id, id) ON DELETE CASCADE,
  CHECK ((due_occurrence IS NULL) = (due_at IS NULL)),
  CHECK (last_processed IS DISTINCT FROM tick_occurrence)
);
SELECT df.enable_tenant_rls('df.master_sync_schedules', 'SELECT, INSERT, UPDATE, DELETE');
