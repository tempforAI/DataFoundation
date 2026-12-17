-- 0004_actions_master.sql:动作与主数据域(06 §7、§8)。
CREATE TABLE df.actions (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                 uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  key                       text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,63}$'),
  name                      text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
  description               text NOT NULL CHECK (length(description) BETWEEN 10 AND 500),
  source_id                 uuid NOT NULL,                      -- 须 allow_actions = true(应用层校验)
  target                    jsonb NOT NULL CHECK (target->>'kind' IN ('sql','http')),
                            -- sql:{kind,statement,target_table,where_mode};http:{kind,write_endpoint}
  params_schema             jsonb NOT NULL CHECK (jsonb_typeof(params_schema) = 'object'),   -- JSON Schema 允许子集(06 §7.2)
  confirm_template          text NOT NULL CHECK (length(confirm_template) BETWEEN 1 AND 300),
  irreversible              boolean NOT NULL DEFAULT true,
  idempotency_key_template  text NOT NULL DEFAULT '' CHECK (length(idempotency_key_template) <= 200),   -- 空 = sha256(动作|版本|规范化参数)
  max_affected_rows         integer CHECK (max_affected_rows BETWEEN 1 AND 1000),   -- SQL 动作必填
  timeout_seconds           integer NOT NULL DEFAULT 10 CHECK (timeout_seconds BETWEEN 1 AND 30),
  agent_enabled             boolean NOT NULL DEFAULT false,     -- 出现在 df__action_propose 的可选清单(11 §4.5)
  enabled                   boolean NOT NULL DEFAULT false,     -- 新建缺省未启用,试跑预演通过后再启用
  version                   integer NOT NULL DEFAULT 1 CHECK (version >= 1),   -- 改 target、params_schema、confirm_template、max_affected_rows 加一
  owner_id                  uuid NOT NULL,
  created_by                uuid,
  created_at                timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at                timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, key),
  FOREIGN KEY (tenant_id, source_id) REFERENCES df.sources (tenant_id, id),   -- 不级联:动作是删除数据源的阻断依赖(06 §3.7)
  CONSTRAINT actions_sql_rows CHECK (target->>'kind' <> 'sql' OR max_affected_rows IS NOT NULL)
);
SELECT df.enable_tenant_rls('df.actions', 'SELECT, INSERT, UPDATE, DELETE');

-- 动作运行。id 即外部动作变更单里的预览编号 ref(02 §12、03 §9.5.1)。历史表:对 actions 不建外键。
CREATE TABLE df.action_runs (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id              uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  action_id              uuid NOT NULL,
  action_key             text NOT NULL,
  action_version         integer NOT NULL,                    -- 预演时的定义版本;执行时不同 → failed(action_changed)
  channel                text NOT NULL CHECK (channel IN ('agent','web')),
  requested_by           uuid NOT NULL,                       -- 发起人(智能体渠道为提问人)
  confirmed_by           uuid,                                -- 执行回调带来的确认人
  external_ref           text CHECK (external_ref IS NULL OR length(external_ref) <= 128),   -- 主程序变更单编号(proposal_id)
  params_masked          jsonb NOT NULL,                      -- 规范化参数,x-df-sensitive 的值为 ***
  params_secret_id       uuid,                                -- 完整参数的封存(sealed_secrets,owner_kind = action_params);执行只用它
  turn_id                uuid,                                -- 令牌 trn;页面渠道为空
  agent_key              text NOT NULL DEFAULT '',            -- _meta zens/agent_key(只作审计)
  trial                  boolean NOT NULL DEFAULT false,      -- _meta zens/trial;为真的运行永不执行(06 §7.7)
  idempotency_key        text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 200),   -- 06 §7.6
  status                 text NOT NULL DEFAULT 'pending_confirmation'
                         CHECK (status IN ('pending_confirmation','running','succeeded','failed','unknown','expired','canceled','rejected')),
  previewable            boolean NOT NULL,                    -- SQL 动作 true;HTTP 动作 false
  preview_affected_rows  integer CHECK (preview_affected_rows IS NULL OR preview_affected_rows >= 0),
  preview_digest         text CHECK (preview_digest IS NULL OR preview_digest ~ '^[0-9a-f]{64}$'),   -- 预览行的摘要;不存预览数据值
  affected_rows          integer,
  http_status            integer,
  response_excerpt       text NOT NULL DEFAULT '' CHECK (octet_length(response_excerpt) <= 4096),   -- HTTP 动作响应前 4 KiB(脱敏)
  error_code             text NOT NULL DEFAULT '',            -- 内部结果码(action_preview_stale 等);对主程序按 06 §7.7 换算
  error_message          text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  propose_request_id     uuid NOT NULL,                       -- 发起请求的 X-Request-ID
  execute_request_id     uuid,
  zens_request_id        text NOT NULL DEFAULT '' CHECK (length(zens_request_id) <= 100),   -- ZenS-Request-ID(两边对账)
  created_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at             timestamptz NOT NULL,                -- 创建 + 30 分钟(执行回调另有 60 秒宽限)
  started_at             timestamptz,
  finished_at            timestamptz,
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, params_secret_id) REFERENCES df.sealed_secrets (tenant_id, id) ON DELETE SET NULL (params_secret_id),
  CONSTRAINT action_runs_expiry CHECK (expires_at <= created_at + interval '30 minutes'),
  CONSTRAINT action_runs_turn CHECK (channel <> 'agent' OR turn_id IS NOT NULL),
  CONSTRAINT action_runs_terminal CHECK (
    (status IN ('succeeded','failed','unknown','expired','canceled','rejected')) = (finished_at IS NOT NULL))
);
-- 同一动作同一幂等键最多一条待确认或执行中的运行(06 §7.6;并发提议由唯一索引兜底)
CREATE UNIQUE INDEX action_runs_open_uidx ON df.action_runs (tenant_id, action_id, idempotency_key)
  WHERE status IN ('pending_confirmation','running');
CREATE INDEX action_runs_succeeded_idx ON df.action_runs (tenant_id, action_id, idempotency_key, finished_at) WHERE status = 'succeeded';
CREATE INDEX action_runs_expiry_idx ON df.action_runs (expires_at) WHERE status = 'pending_confirmation';
CREATE INDEX action_runs_turn_idx ON df.action_runs (tenant_id, turn_id) WHERE turn_id IS NOT NULL;
CREATE INDEX action_runs_list_idx ON df.action_runs (tenant_id, created_at DESC);
SELECT df.enable_tenant_rls('df.action_runs', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.master_syncs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  key                text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,63}$'),
  name               text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
  source_dataset_id  uuid NOT NULL,
  object_type        text NOT NULL CHECK (length(object_type) BETWEEN 1 AND 64),   -- 主程序对象类型 key
  identity           jsonb NOT NULL CHECK (identity->>'mode' IN ('identity','unique_property')),   -- {mode, parts:[{property,column}]}
  fields             jsonb NOT NULL CHECK (jsonb_typeof(fields) = 'array'),   -- [{property, column|constant, transform?}]
  filter             text NOT NULL DEFAULT '' CHECK (length(filter) <= 2000),   -- 对来源数据集的布尔表达式(网关同一套校验)
  schedule           jsonb NOT NULL CHECK (schedule->>'type' IN ('manual','cron')),
  delete_policy      jsonb NOT NULL DEFAULT '{"mode":"none"}' CHECK (delete_policy->>'mode' IN ('none','mark')),
  batch_size         integer NOT NULL DEFAULT 500 CHECK (batch_size BETWEEN 1 AND 500),   -- 02 §8.4
  enabled            boolean NOT NULL DEFAULT false,
  state              text NOT NULL DEFAULT 'ok' CHECK (state IN ('ok','invalid','paused_upstream')),
  invalid_reason     jsonb,                                   -- mapping_invalid 的差异
  owner_id           uuid NOT NULL,
  created_by         uuid,
  created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, key),
  FOREIGN KEY (tenant_id, source_dataset_id) REFERENCES df.datasets (tenant_id, id)   -- 不级联:阻断依赖
);
SELECT df.enable_tenant_rls('df.master_syncs', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.master_sync_runs (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id            uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  master_sync_id       uuid NOT NULL,
  trigger              text NOT NULL CHECK (trigger IN ('schedule','manual','retry')),
  full_reconcile       boolean NOT NULL DEFAULT false,      -- full = true 的对账运行(不跳过未变行)
  status               text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','canceled')),
  source_rows          bigint NOT NULL DEFAULT 0,           -- 以下计数见 06 §8.7
  invalid_rows         bigint NOT NULL DEFAULT 0,
  duplicate_rows       bigint NOT NULL DEFAULT 0,
  unchanged_skipped    bigint NOT NULL DEFAULT 0,
  sent                 bigint NOT NULL DEFAULT 0,
  created              bigint NOT NULL DEFAULT 0,
  updated              bigint NOT NULL DEFAULT 0,
  unchanged_by_target  bigint NOT NULL DEFAULT 0,
  failed               bigint NOT NULL DEFAULT 0,
  missing_in_source    bigint NOT NULL DEFAULT 0,
  marked_deleted       bigint NOT NULL DEFAULT 0,
  problems_count       bigint NOT NULL DEFAULT 0,           -- 超过 5000 条只计数不存
  checkpoint           bytea CHECK (checkpoint IS NULL OR octet_length(checkpoint) = 32),   -- 已处理到的识别值摘要(断点)
  error_code           text NOT NULL DEFAULT '',            -- mapping_invalid、zens_unavailable、source_too_large…
  error_message        text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  job_id               uuid,
  requested_by         uuid,
  started_at           timestamptz,
  finished_at          timestamptz,
  created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, master_sync_id) REFERENCES df.master_syncs (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX master_sync_runs_list_idx ON df.master_sync_runs (tenant_id, master_sync_id, created_at DESC);
-- 同一映射不并发(06 §8.5 → 409 master_sync_running)
CREATE UNIQUE INDEX master_sync_runs_active_uidx ON df.master_sync_runs (tenant_id, master_sync_id) WHERE status IN ('queued','running');
SELECT df.enable_tenant_rls('df.master_sync_runs', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.master_sync_problems (
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  run_id          uuid NOT NULL,
  seq             integer NOT NULL CHECK (seq BETWEEN 1 AND 5000),
  row_number      bigint,                                   -- 来源行号(有则给)
  identity_value  text NOT NULL DEFAULT '' CHECK (length(identity_value) <= 800),
  property        text NOT NULL DEFAULT '',
  code            text NOT NULL,                            -- identity_incomplete、option_not_found、主程序条目级码(如 field_forbidden)…
  message         text NOT NULL DEFAULT '' CHECK (length(message) <= 500),
  PRIMARY KEY (tenant_id, run_id, seq),
  FOREIGN KEY (tenant_id, run_id) REFERENCES df.master_sync_runs (tenant_id, id) ON DELETE CASCADE
);
SELECT df.enable_tenant_rls('df.master_sync_problems', 'SELECT, INSERT, DELETE');

CREATE TABLE df.master_sync_state (
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  master_sync_id   uuid NOT NULL,
  identity_digest  bytea NOT NULL CHECK (octet_length(identity_digest) = 32),   -- 归一化识别值的 SHA-256
  payload_digest   bytea NOT NULL CHECK (octet_length(payload_digest) = 32),    -- 规范化载荷的 SHA-256
  record_id        uuid,                                    -- 主程序返回的记录 id
  last_written_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  marked_deleted   boolean NOT NULL DEFAULT false,
  missing_since    timestamptz,                             -- 完整运行里来源不再出现的时刻
  PRIMARY KEY (tenant_id, master_sync_id, identity_digest),
  FOREIGN KEY (tenant_id, master_sync_id) REFERENCES df.master_syncs (tenant_id, id) ON DELETE CASCADE
);
SELECT df.enable_tenant_rls('df.master_sync_state', 'SELECT, INSERT, UPDATE, DELETE');
