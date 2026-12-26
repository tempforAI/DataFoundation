-- 0014_audit_export_kind.sql: separate audit export claim kind; old workers never claim it.
ALTER TABLE df.df_jobs DROP CONSTRAINT df_jobs_kind_check;
ALTER TABLE df.df_jobs ADD CONSTRAINT df_jobs_kind_check CHECK (kind IN (
    'sync_run','model_run','quality_check','ontology_mirror','lake_maintenance','sync_key_scan',
    'master_sync','source_discovery','source_health','file_ingest','file_snapshot_migrate',
    'action_expire','action_execute','credential_rewrap',                                   -- 08 §8.9 的 14 种
    'export_run','audit_export_run','ai_catalog','ai_api_spec','ai_quality_suggest','ai_embed',               -- 导出与异步智能任务(13 §7.1、10 §6、10 §2.7)
    'subscription_send','audit_anchor','audit_verify','retention_cleanup'));
