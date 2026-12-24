-- 0005_pipeline.sql:同步与建模域(08 §5–§11)。
CREATE TABLE df.syncs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  name               text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
  source_dataset_id  uuid NOT NULL,                         -- 直连(含 sqlserver 拉取类)或 api 数据集
  target_name        text NOT NULL CHECK (target_name ~ '^[a-z][a-z0-9_]{0,62}$'),   -- 原始层表名;逻辑名 raw.<target_name>
  target_dataset_id  uuid,                                  -- 首次运行建表后回填
  mode               text NOT NULL CHECK (mode IN ('full','incremental','merge')),
  columns            jsonb NOT NULL DEFAULT '"*"' CHECK (columns = '"*"'::jsonb OR jsonb_typeof(columns) = 'array'),
  primary_key        text[] NOT NULL DEFAULT '{}',
  cursor_spec        jsonb,                                 -- {"column","initial_value","lookback"};incremental 不许 lookback
  filter             text NOT NULL DEFAULT '' CHECK (length(filter) <= 2000),
  delete_detection   jsonb NOT NULL DEFAULT '{"mode":"none"}' CHECK (delete_detection->>'mode' IN ('none','soft_column','key_scan')),
  schedule           jsonb NOT NULL CHECK (schedule->>'type' IN ('manual','cron')),   -- {"type","cron","timezone"}
  chunk_rows         integer NOT NULL DEFAULT 1000000 CHECK (chunk_rows BETWEEN 10000 AND 10000000),
  max_rows_per_run   bigint NOT NULL DEFAULT 50000000 CHECK (max_rows_per_run > 0),
  timeout_seconds    integer NOT NULL DEFAULT 7200 CHECK (timeout_seconds BETWEEN 60 AND 43200),
  enabled            boolean NOT NULL DEFAULT true,
  state              text NOT NULL DEFAULT 'active' CHECK (state IN ('active','paused_upstream','upstream_deleted')),
  cursor_value       text,                                  -- 游标缓存;每次运行先按湖仓提交信息对账(08 §6.5)
  last_run_id        uuid,
  last_success_at    timestamptz,
  owner_id           uuid NOT NULL,
  created_by         uuid,
  created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, target_name),
  FOREIGN KEY (tenant_id, source_dataset_id) REFERENCES df.datasets (tenant_id, id),   -- 不级联:来源数据集删除前须先删同步
  FOREIGN KEY (tenant_id, target_dataset_id) REFERENCES df.datasets (tenant_id, id) ON DELETE SET NULL (target_dataset_id),
  CONSTRAINT syncs_mode_shape CHECK (
       mode = 'full'
    OR (mode = 'incremental' AND cursor_spec IS NOT NULL AND NOT (cursor_spec ? 'lookback'))
    OR (mode = 'merge' AND cursor_spec IS NOT NULL AND cardinality(primary_key) >= 1))
);
SELECT df.enable_tenant_rls('df.syncs', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.sync_runs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  sync_id            uuid NOT NULL,
  trigger            text NOT NULL CHECK (trigger IN ('schedule','manual','upstream','retry')),
  status             text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','canceled','skipped')),
  mode               text NOT NULL CHECK (mode IN ('full','incremental','merge')),
  rows_read          bigint NOT NULL DEFAULT 0,
  rows_inserted      bigint NOT NULL DEFAULT 0,
  rows_updated       bigint NOT NULL DEFAULT 0,
  rows_soft_deleted  bigint NOT NULL DEFAULT 0,
  cast_failures      bigint NOT NULL DEFAULT 0,
  cursor_before      text,
  cursor_after       text,
  snapshot_ids       bigint[] NOT NULL DEFAULT '{}',        -- 分块时多个(08 §6.6)
  bytes_written      bigint NOT NULL DEFAULT 0,
  chunks_done        integer NOT NULL DEFAULT 0,
  warnings           jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(warnings) = 'array'),   -- new_source_columns 等
  error_code         text NOT NULL DEFAULT '',              -- 运行记录原因码(08 §14 末段)
  error_message      text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  job_id             uuid,
  requested_by       uuid,
  started_at         timestamptz,
  finished_at        timestamptz,
  duration_ms        integer,
  created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, sync_id) REFERENCES df.syncs (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX sync_runs_list_idx ON df.sync_runs (tenant_id, sync_id, created_at DESC);
SELECT df.enable_tenant_rls('df.sync_runs', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.models (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  layer              text NOT NULL CHECK (layer IN ('dwd','dws','ads')),
  name               text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$' AND name !~ '^(df_|_)'),   -- 输出逻辑名 <layer>.<name>
  sql                text NOT NULL CHECK (octet_length(sql) <= 102400),   -- ≤ 100 KB(08 §7.1)
  materialization    text NOT NULL DEFAULT 'table' CHECK (materialization IN ('view','table','incremental')),
  primary_key        text[] NOT NULL DEFAULT '{}',
  incremental        jsonb,                                 -- {"cursor_column","lookback","on_schema_change"}
  partition_by       text[] NOT NULL DEFAULT '{}',
  sort_by            text[] NOT NULL DEFAULT '{}',
  trigger            jsonb NOT NULL DEFAULT '{"type":"upstream"}' CHECK (trigger->>'type' IN ('upstream','cron','manual')),
  owner_id           uuid NOT NULL,
  description        text NOT NULL CHECK (length(description) BETWEEN 10 AND 1000),
  column_docs        jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(column_docs) = 'object'),
  timeout_seconds    integer NOT NULL DEFAULT 3600 CHECK (timeout_seconds BETWEEN 60 AND 43200),
  enabled            boolean NOT NULL DEFAULT true,
  version            integer NOT NULL DEFAULT 1 CHECK (version >= 1),   -- 改 sql、物化、主键、增量设置加一
  output_dataset_id  uuid,                                  -- 输出数据集(首次物化或 view 创建后回填)
  column_lineage     text NOT NULL DEFAULT 'full' CHECK (column_lineage IN ('full','partial')),
  needs_owner        boolean NOT NULL DEFAULT false,        -- 负责人失去授权或被停用(08 §7.6)
  last_run_id        uuid,
  created_by         uuid,
  created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, layer, name),
  UNIQUE (tenant_id, output_dataset_id),
  FOREIGN KEY (tenant_id, output_dataset_id) REFERENCES df.datasets (tenant_id, id),
  CONSTRAINT models_incremental_shape CHECK (
    materialization <> 'incremental' OR (incremental IS NOT NULL AND cardinality(primary_key) >= 1))
);
SELECT df.enable_tenant_rls('df.models', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.model_runs (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  model_id       uuid NOT NULL,
  model_version  integer NOT NULL,
  trigger        text NOT NULL CHECK (trigger IN ('schedule','manual','upstream','batch','retry')),
  scope          text NOT NULL DEFAULT 'self' CHECK (scope IN ('self','downstream','rebuild')),   -- 13 §6.11 的运行范围
  batch_id       uuid,                                      -- 批量运行(拓扑序)共用一个编号
  status         text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','canceled','skipped')),
  skip_reason    text NOT NULL DEFAULT '' CHECK (skip_reason IN ('','upstream_failed','upstream_quality_failed','upstream_disabled')),
  rows_written   bigint,
  snapshot_id    bigint,                                    -- 物化提交的 DuckLake 快照号(view 物化为空)
  warnings       jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(warnings) = 'array'),   -- upstream_still_running 等
  error_code     text NOT NULL DEFAULT '',                  -- model_source_forbidden、model_duplicate_keys…
  error_message  text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  job_id         uuid,
  requested_by   uuid,
  started_at     timestamptz,
  finished_at    timestamptz,
  duration_ms    integer,
  created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, model_id) REFERENCES df.models (tenant_id, id) ON DELETE CASCADE,
  CONSTRAINT model_runs_skip_shape CHECK ((status = 'skipped') = (skip_reason <> ''))
);
CREATE INDEX model_runs_list_idx ON df.model_runs (tenant_id, model_id, created_at DESC);
CREATE INDEX model_runs_active_idx ON df.model_runs (tenant_id, model_id) WHERE status IN ('queued','running');   -- 拓扑执行查上游(08 §7.4)
SELECT df.enable_tenant_rls('df.model_runs', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.mirror_objects (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  object_key        text NOT NULL CHECK (object_key ~ '^[a-z][a-z0-9]*(_[a-z0-9]+)*$'),   -- 主程序对象 key(无连续下划线)
  enabled           boolean NOT NULL DEFAULT true,
  interval_minutes  integer NOT NULL DEFAULT 10 CHECK (interval_minutes BETWEEN 5 AND 1440),
  dataset_id        uuid,                                   -- zens.<object_key> 数据集
  ontology_seq      bigint,                                 -- 上次镜像所用的本体版本(08 §11.5)
  cursor            text,                                   -- 03 增量变更接口的 next_cursor(不透明串)
  status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active','canceled','upstream_deleted')),
  last_run_id       uuid,
  last_success_at   timestamptz,
  row_count         bigint,
  created_by        uuid,
  created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, object_key),
  FOREIGN KEY (tenant_id, dataset_id) REFERENCES df.datasets (tenant_id, id) ON DELETE SET NULL (dataset_id)
);
SELECT df.enable_tenant_rls('df.mirror_objects', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.mirror_runs (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  mirror_object_id  uuid NOT NULL,
  trigger           text NOT NULL CHECK (trigger IN ('schedule','manual','retry')),
  full_rebuild      boolean NOT NULL DEFAULT false,
  status            text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','canceled')),
  rows_upserted     bigint NOT NULL DEFAULT 0,
  rows_deleted      bigint NOT NULL DEFAULT 0,
  links_written     bigint NOT NULL DEFAULT 0,              -- zens.link__<关系 key> 写入行数
  cursor_before     text,
  cursor_after      text,
  snapshot_ids      bigint[] NOT NULL DEFAULT '{}',
  error_code        text NOT NULL DEFAULT '',               -- zens_unavailable(可重试)
  error_message     text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  job_id            uuid,
  started_at        timestamptz,
  finished_at       timestamptz,
  created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, mirror_object_id) REFERENCES df.mirror_objects (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX mirror_runs_list_idx ON df.mirror_runs (tenant_id, mirror_object_id, created_at DESC);
SELECT df.enable_tenant_rls('df.mirror_runs', 'SELECT, INSERT, UPDATE, DELETE');

-- 血缘与依赖(08 §9)。节点 id 用文本:多数是 uuid 的字符串形式;指标为指标 key;卡片为 <面板 id>/<卡片 id>。
CREATE TABLE df.lineage_edges (
  tenant_id   uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  from_type   text NOT NULL CHECK (from_type IN ('source','dataset','metric','widget','action')),
  from_id     text NOT NULL,
  to_type     text NOT NULL CHECK (to_type IN ('source','dataset','metric','widget','dashboard','data_api','verified_query','master_sync')),
  to_id       text NOT NULL,
  via_type    text NOT NULL CHECK (via_type IN ('registration','sync','model','mirror','upload','semantic','dashboard','data_api',
                                                'verified_query','master_sync','action')),
  via_id      text NOT NULL,                                -- 产生这条边的对象(按它整体替换)
  updated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, from_type, from_id, to_type, to_id, via_type, via_id)
);
CREATE INDEX lineage_edges_to_idx ON df.lineage_edges (tenant_id, to_type, to_id);       -- 向上游走
CREATE INDEX lineage_edges_via_idx ON df.lineage_edges (tenant_id, via_type, via_id);    -- 按产生者整体替换
SELECT df.enable_tenant_rls('df.lineage_edges', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.lineage_columns (
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  to_dataset_id    uuid NOT NULL,
  to_column        text NOT NULL,
  from_dataset_id  uuid NOT NULL,
  from_column      text NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('direct','aggregated','derived','filter')),   -- filter 不参与敏感级传播
  via_type         text NOT NULL CHECK (via_type IN ('sync','model','mirror')),
  via_id           text NOT NULL,
  updated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, to_dataset_id, to_column, from_dataset_id, from_column, via_id)
);
CREATE INDEX lineage_columns_from_idx ON df.lineage_columns (tenant_id, from_dataset_id, from_column);
CREATE INDEX lineage_columns_via_idx ON df.lineage_columns (tenant_id, via_type, via_id);
SELECT df.enable_tenant_rls('df.lineage_columns', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.quality_rules (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  dataset_id     uuid NOT NULL,
  name           text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
  description    text NOT NULL DEFAULT '' CHECK (length(description) <= 200),
  type           text NOT NULL CHECK (type IN ('not_null','unique','range','enum','freshness','row_count','custom_sql')),
  params         jsonb NOT NULL CHECK (jsonb_typeof(params) = 'object'),
  severity       text NOT NULL DEFAULT 'warn' CHECK (severity IN ('warn','block')),
  threshold      jsonb NOT NULL DEFAULT '{"max_violations":0}' CHECK (threshold ? 'max_violations' OR threshold ? 'max_ratio'),
  run_on         text NOT NULL CHECK (run_on IN ('after_write','cron','manual')),
  schedule       jsonb,                                     -- run_on = cron 时必填
  owner_id       uuid NOT NULL,
  enabled        boolean NOT NULL DEFAULT true,
  system_origin  text NOT NULL DEFAULT '' CHECK (system_origin IN ('','semantic_entity')),   -- 语义发布登记的「唯一」系统规则(09 §2.2)
  created_by     uuid,
  created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, dataset_id) REFERENCES df.datasets (tenant_id, id) ON DELETE CASCADE,
  CONSTRAINT quality_rules_schedule_shape CHECK ((run_on = 'cron') = (schedule IS NOT NULL))
);
CREATE INDEX quality_rules_dataset_idx ON df.quality_rules (tenant_id, dataset_id);
SELECT df.enable_tenant_rls('df.quality_rules', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.quality_results (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  rule_id      uuid NOT NULL,
  dataset_id   uuid NOT NULL,
  snapshot_id  bigint,                                      -- after_write 时钉住的快照(08 §10.2)
  status       text NOT NULL CHECK (status IN ('pass','fail','error')),
  violations   bigint,
  total        bigint,
  ratio        double precision,
  sample_keys  jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(sample_keys) = 'array'),   -- ≤ 10 个违规行主键值;不存其他列
  duration_ms  integer,
  job_id       uuid,
  error_code   text NOT NULL DEFAULT '',
  started_at   timestamptz NOT NULL,
  finished_at  timestamptz NOT NULL,
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, rule_id) REFERENCES df.quality_rules (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX quality_results_rule_idx ON df.quality_results (tenant_id, rule_id, finished_at DESC);
CREATE INDEX quality_results_dataset_idx ON df.quality_results (tenant_id, dataset_id, finished_at DESC);
SELECT df.enable_tenant_rls('df.quality_results', 'SELECT, INSERT, DELETE');

CREATE TABLE df.lake_maintenance_runs (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  run_date        date NOT NULL,                            -- 业务时区的日期
  status          text NOT NULL DEFAULT 'running' CHECK (status IN ('running','succeeded','partial','failed','skipped')),
  skipped_reason  text NOT NULL DEFAULT '' CHECK (skipped_reason IN ('','backup_in_progress','lake_disabled')),
  steps           jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(steps) = 'array'),
                  -- [{"step":1..6,"call","status","files_processed","bytes_freed","duration_ms","error"}](08 §4.6 六步)
  lake_bytes_after bigint,
  job_id          uuid,
  started_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at     timestamptz,
  UNIQUE (tenant_id, run_date)
);
SELECT df.enable_tenant_rls('df.lake_maintenance_runs', 'SELECT, INSERT, UPDATE, DELETE');
