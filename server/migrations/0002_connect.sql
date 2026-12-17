-- 0002_connect.sql:连接与数据集域(06、07 §4、08 §4.4)。
CREATE TABLE df.sources (
  id                           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  key                          text NOT NULL CHECK (
                                 key ~ '^[a-z][a-z0-9_]{1,31}$'
                                 AND key NOT IN ('raw','dwd','dws','ads','zens','lake','main','temp','system','memory',
                                                 'information_schema','pg_catalog','df','result')
                                 AND key !~ '^src_'),       -- 源键 = 数据空间名(06 §2.1;result 为保留空间,07 §18.4)
  name                         text NOT NULL CHECK (length(name) BETWEEN 1 AND 50 AND name = btrim(name)),
  type                         text NOT NULL CHECK (type IN ('mysql','postgresql','sqlserver','http_api','file')),   -- 期一开放的类型(06 §1.3)
  description                  text NOT NULL DEFAULT '' CHECK (length(description) <= 500),
  config                       jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(config) = 'object'),   -- 非机密配置(06 §2.3–§2.7);凭证在 sealed_secrets
  allow_actions                boolean NOT NULL DEFAULT false,      -- 为真才能作动作目标(06 §7)
  max_concurrency              integer NOT NULL CHECK (max_concurrency BETWEEN 1 AND 16),   -- 缺省 4,HTTP 为 2(应用层给)
  query_timeout_seconds        integer NOT NULL DEFAULT 30 CHECK (query_timeout_seconds BETWEEN 1 AND 300),
  lifecycle                    text NOT NULL DEFAULT 'draft' CHECK (lifecycle IN ('draft','enabled','disabled','deleted')),
  connectivity_status          text NOT NULL DEFAULT 'unknown' CHECK (connectivity_status IN ('unknown','ok','failed')),
  connectivity_category        text NOT NULL DEFAULT '' CHECK (connectivity_category IN ('','ok','dns_failed','egress_blocked',
                                 'connect_timeout','connect_refused','tls_failed','auth_failed','database_not_found',
                                 'permission_denied','protocol_error','upstream_error','timeout','unknown')),   -- 06 §3.3
  connectivity_checked_at      timestamptz,
  connectivity_config_version  integer,                              -- 最近一次测试所用的 config_version;与 config_version 相等才可启用
  discovery_status             text NOT NULL DEFAULT 'never' CHECK (discovery_status IN ('never','running','succeeded','failed','stale')),
  discovered_at                timestamptz,
  config_version               integer NOT NULL DEFAULT 1 CHECK (config_version >= 1),       -- 改 config 或凭证加一;引擎实例据此换代
  credential_version           integer NOT NULL DEFAULT 0 CHECK (credential_version >= 0),   -- 凭证槽位每次替换或清除加一
  owner_id                     uuid NOT NULL,
  created_by                   uuid,
  created_at                   timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at                   timestamptz NOT NULL DEFAULT clock_timestamp(),
  deleted_at                   timestamptz,
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, key),                                           -- 含已删除行:30 天内源键不可复用
  CONSTRAINT sources_deleted_shape CHECK ((lifecycle = 'deleted') = (deleted_at IS NOT NULL))
  -- 「启用前提:当前配置测试通过」只在启用那一刻判(06 §3.1 第 1 条,409 source_not_verified),不写成 CHECK:
  -- 已启用的数据源健康检查失败时连通线变 failed 但不自动停用(06 §3.1 第 2 条)。
);
CREATE UNIQUE INDEX sources_name_uidx ON df.sources (tenant_id, lower(name)) WHERE lifecycle <> 'deleted';   -- 名称忽略大小写唯一
CREATE INDEX sources_lifecycle_idx ON df.sources (tenant_id, lifecycle);
SELECT df.enable_tenant_rls('df.sources', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.source_discoveries (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  source_id       uuid NOT NULL,
  seq             integer NOT NULL CHECK (seq >= 1),            -- 该数据源的第几次发现
  status          text NOT NULL DEFAULT 'running' CHECK (status IN ('running','succeeded','failed')),
  config_version  integer NOT NULL,
  job_id          uuid,
  object_count    integer NOT NULL DEFAULT 0 CHECK (object_count BETWEEN 0 AND 5000),   -- 上限 5000 张(06 §3.4)
  column_count    integer NOT NULL DEFAULT 0,
  truncated       boolean NOT NULL DEFAULT false,               -- 超 5000 张截断,警告 discovery_truncated
  warnings        jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(warnings) = 'array'),
  diff            jsonb,                                        -- 与上一次成功批次的差异:表增删、列增删、类型变化、主键变化
  error_code      text NOT NULL DEFAULT '',
  error_message   text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  started_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at     timestamptz,
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, source_id, seq),
  FOREIGN KEY (tenant_id, source_id) REFERENCES df.sources (tenant_id, id) ON DELETE CASCADE
);
-- 同一数据源同时只能有一个发现(06 §3.4 → 409 discovery_in_progress)
CREATE UNIQUE INDEX source_discoveries_running_uidx ON df.source_discoveries (tenant_id, source_id) WHERE status = 'running';
SELECT df.enable_tenant_rls('df.source_discoveries', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.source_objects (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  discovery_id    uuid NOT NULL,
  schema_name     text NOT NULL DEFAULT '',                     -- 库/模式;接口与文件为空串
  object_name     text NOT NULL,                                -- 表名、视图名、端点 key、工作表名
  object_kind     text NOT NULL CHECK (object_kind IN ('table','view','endpoint','sheet','csv')),
  table_engine    text NOT NULL DEFAULT '',                     -- mysql 的 ENGINE;非事务引擎不能作 SQL 动作目标(06 §7.3.1 第 4 条)
  row_estimate    bigint,
  bytes_estimate  bigint,
  primary_key     text[] NOT NULL DEFAULT '{}',
  comment         text NOT NULL DEFAULT '',
  hidden          boolean NOT NULL DEFAULT false,               -- xlsx 隐藏工作表(缺省不选)
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, discovery_id, schema_name, object_name),
  FOREIGN KEY (tenant_id, discovery_id) REFERENCES df.source_discoveries (tenant_id, id) ON DELETE CASCADE
);
SELECT df.enable_tenant_rls('df.source_objects', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.source_object_columns (
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  object_id     uuid NOT NULL,
  ordinal       integer NOT NULL CHECK (ordinal BETWEEN 1 AND 1000),   -- 每表 ≤ 1000 列(06 §3.4)
  name          text NOT NULL,                                  -- 源端原名
  native_type   text NOT NULL,
  logical_type  df.logical_type NOT NULL,                       -- 06 §2.9;映射不了为 unknown(列出,缺省不进数据集)
  nullable      boolean NOT NULL DEFAULT true,
  comment       text NOT NULL DEFAULT '',
  inferred      boolean NOT NULL DEFAULT false,                 -- HTTP 读端点未声明 fields 时按样本推断
  PRIMARY KEY (tenant_id, object_id, ordinal),
  UNIQUE (tenant_id, object_id, name),
  FOREIGN KEY (tenant_id, object_id) REFERENCES df.source_objects (tenant_id, id) ON DELETE CASCADE
);
SELECT df.enable_tenant_rls('df.source_object_columns', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.file_versions (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id            uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  source_id            uuid NOT NULL,                           -- type = 'file' 的数据源
  file_name            text NOT NULL CHECK (length(file_name) BETWEEN 1 AND 255),   -- 已去掉控制字符与路径分隔符(15 T-26)
  size_bytes           bigint NOT NULL CHECK (size_bytes BETWEEN 0 AND 104857600),    -- ≤ 100 MiB(06 §6.1)
  sha256               text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  format               text CHECK (format IN ('csv','xlsx')),
  encoding             text NOT NULL DEFAULT '',
  encoding_confidence  real,
  options              jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(options) = 'object'),   -- 06 §2.7 的字段
  sheets               jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(sheets) = 'array'),     -- [{name,hidden,selected,rows,cols,table}]
  status               text NOT NULL DEFAULT 'uploaded' CHECK (status IN ('uploaded','parsing','ready','failed')),
  error_code           text NOT NULL DEFAULT '',                -- file_parse_failed、file_limits_exceeded、file_type_unsupported
  error_details        jsonb,
  cast_failures        jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(cast_failures) = 'object'),   -- 列名 → 失败计数
  original_path        text NOT NULL CHECK (original_path ~ '^incoming/[0-9a-f-]{36}/'),   -- 相对 DF_DATA_DIR
  original_deleted_at  timestamptz,
  uploaded_by          uuid NOT NULL,
  job_id               uuid,
  created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
  parsed_at            timestamptz,
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, source_id) REFERENCES df.sources (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX file_versions_source_idx ON df.file_versions (tenant_id, source_id, created_at DESC);
SELECT df.enable_tenant_rls('df.file_versions', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.datasets (
  id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  space                    text NOT NULL CHECK (space ~ '^[a-z][a-z0-9_]{0,62}$' AND space <> 'result'),   -- 源键或 raw/dwd/dws/ads/zens
  name                     text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$' AND name !~ '^(df_|_)'),     -- 逻辑名 = space.name
  kind                     text NOT NULL CHECK (kind IN ('federated','lake','api')),
  storage                  text CHECK (storage IN ('ducklake','file_snapshot')),   -- 只用于 lake:档 2 湖表 / 档 1 Parquet 快照(06 §6.2)
  origin                   text NOT NULL CHECK (origin IN ('table','view_sql','endpoint','sync','upload','model','mirror')),
  source_id                uuid,                                -- federated、api 必填;湖表为空(来源走血缘)
  physical                 jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(physical) = 'object'),
                           -- table:{"schema","table"};endpoint:{"endpoint"};file_snapshot:{"file_version_id","path"};湖表不需要(物理名 = lake.<space>.<name>)
  view_sql                 text CHECK (view_sql IS NULL OR length(view_sql) <= 100000),   -- 视图 SQL 登记方式(06 §4.1)
  label                    text NOT NULL DEFAULT '' CHECK (length(label) <= 50),          -- 中文名
  description              text NOT NULL DEFAULT '' CHECK (length(description) <= 1000),
  row_meaning              text NOT NULL DEFAULT '' CHECK (length(row_meaning) <= 60),    -- 「每行是什么」(10 §4.2)
  primary_key              text[] NOT NULL DEFAULT '{}',
  required_filters         text[] NOT NULL DEFAULT '{}' CHECK (cardinality(required_filters) <= 5),   -- 07 §20.1
  api_has_required_params  boolean NOT NULL DEFAULT false,      -- 有必填参数的读端点不能进 SQL(06 §5.4)
  owner_id                 uuid NOT NULL,
  row_estimate             bigint,
  schema_drift             jsonb,                               -- 结构漂移明细(06 §3.4);为空 = 无漂移
  upstream_deleted         boolean NOT NULL DEFAULT false,      -- 来源数据源已删除、湖表保留(06 §3.7)
  last_loaded_at           timestamptz,                         -- 新鲜度:最近一次写入提交时刻
  last_snapshot_id         bigint,                              -- 湖表最近一次写入的 DuckLake 快照号
  quality_status           text NOT NULL DEFAULT 'unknown' CHECK (quality_status IN ('ok','warn','failed','unknown')),   -- 08 §10.3
  created_by               uuid,
  created_at               timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at               timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, space, name),
  FOREIGN KEY (tenant_id, source_id) REFERENCES df.sources (tenant_id, id) ON DELETE SET NULL (source_id),
  CONSTRAINT datasets_kind_shape CHECK (
       (kind = 'federated' AND storage IS NULL AND source_id IS NOT NULL AND origin IN ('table','view_sql'))
    OR (kind = 'api'       AND storage IS NULL AND source_id IS NOT NULL AND origin = 'endpoint')
    OR (kind = 'lake'      AND storage IS NOT NULL AND origin IN ('sync','upload','model','mirror'))),
  CONSTRAINT datasets_view_sql_shape CHECK ((origin = 'view_sql') = (view_sql IS NOT NULL)),
  CONSTRAINT datasets_lake_space CHECK (kind <> 'lake' OR space IN ('raw','dwd','dws','ads','zens')),
  CONSTRAINT datasets_file_snapshot CHECK (storage IS DISTINCT FROM 'file_snapshot' OR (space = 'raw' AND origin = 'upload')),
  CONSTRAINT datasets_api_params CHECK (kind = 'api' OR NOT api_has_required_params)
);
CREATE INDEX datasets_source_idx ON df.datasets (tenant_id, source_id) WHERE source_id IS NOT NULL;
SELECT df.enable_tenant_rls('df.datasets', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.dataset_columns (
  id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  dataset_id               uuid NOT NULL,
  ordinal                  integer NOT NULL CHECK (ordinal >= 1),
  name                     text NOT NULL CHECK (name ~ '^[a-z_][a-z0-9_]{0,62}$'),   -- 逻辑列名(07 §1);系统列以 _df_ 开头
  label                    text NOT NULL DEFAULT '' CHECK (length(label) <= 50),
  logical_type             df.logical_type NOT NULL,
  engine_type              text NOT NULL,                       -- 引擎类型名(VARCHAR、DECIMAL(18,2)…)
  nullable                 boolean NOT NULL DEFAULT true,
  semantic_type            df.semantic_type,                    -- 业务类型(10 §4.2;未采纳的建议不写这里)
  sensitivity              df.sensitivity NOT NULL DEFAULT 'internal',   -- 推不出为 internal(07 §9.5)
  sensitivity_pending      boolean NOT NULL DEFAULT false,      -- 刷新时新出现的列置 masked 并待确认(07 §9.5)
  sensitivity_auto_raised  boolean NOT NULL DEFAULT false,      -- 智能编目自动上调,待复核(10 §4.2)
  mask_fn                  text CHECK (mask_fn IN ('mask_phone','mask_email','mask_id','mask_bank','mask_name','mask_address',
                                                   'mask_money_band','mask_year','mask_text','mask_null')),   -- 07 §9.3;空 = 按业务类型缺省
  description              text NOT NULL DEFAULT '' CHECK (length(description) <= 500),
  is_system                boolean NOT NULL DEFAULT false,      -- _df_* 系统列,不进默认列清单与智能体
  suspected_credential     boolean NOT NULL DEFAULT false,      -- 「疑似凭证」(10 §4.2)
  deprecated               boolean NOT NULL DEFAULT false,      -- 镜像列对应的属性已归档(08 §11.5)
  removed_at               timestamptz,                         -- 源端已删列:网关按不存在处理,引用它的行过滤按 FALSE(07 §9.5)
  source_column            text NOT NULL DEFAULT '',            -- 源端原名(与逻辑名不同时)
  created_at               timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at               timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, dataset_id, name),
  FOREIGN KEY (tenant_id, dataset_id) REFERENCES df.datasets (tenant_id, id) ON DELETE CASCADE,
  CONSTRAINT dataset_columns_secret_types CHECK (
    semantic_type IS NULL OR semantic_type NOT IN ('id_card','bank') OR sensitivity = 'secret')   -- 主程序契约§6.2:不得低于 secret
);
SELECT df.enable_tenant_rls('df.dataset_columns', 'SELECT, INSERT, UPDATE, DELETE');
