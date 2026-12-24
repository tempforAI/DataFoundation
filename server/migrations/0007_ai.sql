-- 0007_ai.sql:智能域(10、11 §5)。
CREATE TABLE df.ai_settings (
  tenant_id               uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  features                jsonb NOT NULL DEFAULT '{"connect":true,"catalog":true,"metric_draft":true,"ask":true,
                                                    "dashboard":true,"insight":true,"model_draft":true,"quality_rule":true}'
                          CHECK (jsonb_typeof(features) = 'object'),   -- 八项能力开关(10 §1、§2.1)
  monthly_token_limit     bigint NOT NULL DEFAULT 5000000 CHECK (monthly_token_limit >= 0),   -- 每自然月(业务时区)输入+输出;0 = 不限
  user_daily_token_limit  bigint NOT NULL DEFAULT 200000 CHECK (user_daily_token_limit >= 0), -- 交互类,每人每天
  samples_to_model        boolean NOT NULL DEFAULT false,      -- 样例值能否进提示词(10 §3.2)
  updated_by              uuid,
  updated_at              timestamptz NOT NULL DEFAULT clock_timestamp()
);
SELECT df.enable_tenant_rls('df.ai_settings', 'SELECT, INSERT, UPDATE');

CREATE TABLE df.ai_usage (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  feature         text NOT NULL CHECK (feature IN ('ai.connect_api','ai.connect_master','ai.catalog','ai.metric_draft','ai.ask',
                                                   'ai.dashboard','ai.insight','ai.model_draft','ai.quality_rule')),
  task            text NOT NULL CHECK (length(task) BETWEEN 1 AND 100),   -- 如 catalog.describe_table、ask.plan
  user_id         uuid,                                       -- 后台任务为空(不计入个人额度)
  channel         text NOT NULL CHECK (channel IN ('web','job')),
  provider        text NOT NULL CHECK (provider IN ('fake','openai_compatible','anthropic')),
  model           text NOT NULL,
  input_tokens    integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
  output_tokens   integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
  latency_ms      integer NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
  outcome         text NOT NULL CHECK (outcome IN ('ok','truncated','refused','error','invalid_output')),
  prompt_version  text NOT NULL DEFAULT '',
  request_id      uuid,                                       -- 与访问审计按请求编号关联(10-36)
  created_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ai_usage_month_idx ON df.ai_usage (tenant_id, created_at);
CREATE INDEX ai_usage_user_idx ON df.ai_usage (tenant_id, user_id, created_at) WHERE user_id IS NOT NULL;
SELECT df.enable_tenant_rls('df.ai_usage', 'SELECT, INSERT');   -- 只增

CREATE TABLE df.ai_suggestions (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  dataset_id       uuid NOT NULL,
  column_name      text,                                      -- 为空 = 数据集级字段(label、description、row_meaning)
  field            text NOT NULL CHECK (field IN ('label','description','row_meaning','semantic_type','sensitivity')),
  suggested_value  jsonb NOT NULL,
  current_value    jsonb,                                     -- 生成建议时的现值(采纳前比对是否已被人改过)
  source           text NOT NULL CHECK (source IN ('rule','model')),
  confidence       real CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
  evidence         text NOT NULL DEFAULT '' CHECK (length(evidence) <= 100),
  status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','rejected','superseded')),
  job_id           uuid,
  decided_by       uuid,
  decided_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (tenant_id, dataset_id) REFERENCES df.datasets (tenant_id, id) ON DELETE CASCADE,
  CONSTRAINT ai_suggestions_column_field CHECK (
    (column_name IS NULL AND field IN ('label','description','row_meaning'))
    OR (column_name IS NOT NULL AND field IN ('label','description','semantic_type','sensitivity')))
);
CREATE INDEX ai_suggestions_pending_idx ON df.ai_suggestions (tenant_id, dataset_id) WHERE status = 'pending';
SELECT df.enable_tenant_rls('df.ai_suggestions', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.ai_drafts (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  kind             text NOT NULL CHECK (kind IN ('api_spec','master_mapping','metric_proposals','model','quality_rules','dashboard')),
  owner_id         uuid NOT NULL,                             -- 发起人;只有本人可读、可选入(10 §7 ai_job_not_found 同口径)
  input            jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(input) = 'object'),   -- 请求摘要(不含文档原文与样例值)
  content          jsonb,                                     -- 产出(结构见 10 各节的输出 Schema);异步未完成时为空
  checks           jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(checks) = 'object'),  -- 校验、试算、合理性、查重
  status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('running','pending','partially_applied','applied','discarded','failed')),
  provider         text NOT NULL DEFAULT '',
  model            text NOT NULL DEFAULT '',
  degraded_reason  text NOT NULL DEFAULT '',                  -- ai_disabled、ai_quota_exceeded、llm_error…(10 §2.6)
  error_code       text NOT NULL DEFAULT '',
  job_id           uuid,
  created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at       timestamptz NOT NULL,                      -- 创建 + 7 天
  CONSTRAINT ai_drafts_ttl CHECK (expires_at <= created_at + interval '7 days')
);
CREATE INDEX ai_drafts_owner_idx ON df.ai_drafts (tenant_id, owner_id, created_at DESC);
SELECT df.enable_tenant_rls('df.ai_drafts', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.verified_queries (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  question       text NOT NULL CHECK (length(question) BETWEEN 1 AND 500),
  question_norm  text NOT NULL,                               -- 09 §3.2 的归一化
  route          text NOT NULL CHECK (route IN ('metric','sql')),
  plan           jsonb NOT NULL CHECK (jsonb_typeof(plan) = 'object'),   -- {"metric_query":…} 或 {"sql":…}
  slots          jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(slots) = 'array'),   -- 可替换的槽位:time_range、类别取值、limit
  answer_note    text NOT NULL DEFAULT '' CHECK (length(answer_note) <= 200),
  status         text NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate','verified','stale','retired')),
  stale_reason   text NOT NULL DEFAULT '',
  depends_on     jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(depends_on) = 'object'),   -- 指标 key 与指纹、数据集与列
  like_count     integer NOT NULL DEFAULT 0,
  use_count      integer NOT NULL DEFAULT 0,
  last_used_at   timestamptz,
  created_by     uuid,
  verified_by    uuid,
  verified_at    timestamptz,
  created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  CONSTRAINT verified_queries_verified_shape CHECK (status <> 'verified' OR (verified_by IS NOT NULL AND verified_at IS NOT NULL))
);
CREATE UNIQUE INDEX verified_queries_norm_uidx ON df.verified_queries (tenant_id, question_norm) WHERE status <> 'retired';
SELECT df.enable_tenant_rls('df.verified_queries', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.ask_sessions (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  user_id       uuid NOT NULL,
  title         text NOT NULL DEFAULT '' CHECK (length(title) <= 100),   -- 首个问句的前 100 字
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  last_turn_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id)
);
CREATE INDEX ask_sessions_user_idx ON df.ask_sessions (tenant_id, user_id, last_turn_at DESC);
SELECT df.enable_tenant_rls('df.ask_sessions', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.ask_turns (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  session_id         uuid NOT NULL,
  user_id            uuid NOT NULL,
  question           text NOT NULL CHECK (length(question) BETWEEN 1 AND 500),
  answer_to          uuid,                                    -- 回答反问时为上一轮的 id
  route              text NOT NULL CHECK (route IN ('metric','sql','clarify','refuse','verified','guide_to_zens','chitchat')),
  plan               jsonb,                                   -- 指标查询或 SQL(逻辑 SQL)
  answer_text        text NOT NULL DEFAULT '' CHECK (length(answer_text) <= 2000),
  result_summary     jsonb,                                   -- {row_count, columns};不存结果行
  clarify            jsonb,
  assumptions        jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(assumptions) = 'array'),
  warnings           jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(warnings) = 'array'),
  verified_query_id  uuid,
  feedback           text CHECK (feedback IN ('up','down')),
  feedback_note      text NOT NULL DEFAULT '' CHECK (length(feedback_note) <= 200),
  provider           text NOT NULL DEFAULT '',
  model              text NOT NULL DEFAULT '',
  degraded_reason    text NOT NULL DEFAULT '',
  duration_ms        integer,
  request_id         uuid,
  created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (tenant_id, session_id) REFERENCES df.ask_sessions (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX ask_turns_session_idx ON df.ask_turns (tenant_id, session_id, created_at);
SELECT df.enable_tenant_rls('df.ask_turns', 'SELECT, INSERT, UPDATE, DELETE');

-- 智能体结果暂存(11 §5;07 §18.4)。按(租户、提问人、回合、编号)查找,三者都取自已验签令牌。
CREATE TABLE df.agent_results (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  user_id          uuid NOT NULL,                             -- 令牌 sub
  turn_id          uuid NOT NULL,                             -- 令牌 trn
  code             text NOT NULL CHECK (code ~ '^r([1-9]|1[0-9]|20)$'),   -- r1…r20,每回合 ≤ 20 个
  tool             text NOT NULL CHECK (tool IN ('sql_query','metric_query')),
  logical_sql      text NOT NULL CHECK (length(logical_sql) <= 100000),
  columns          jsonb NOT NULL CHECK (jsonb_typeof(columns) = 'array'),       -- [{name,type}]
  source_datasets  jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(source_datasets) = 'array'),   -- [{dataset_id, snapshot_id}]
  created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at       timestamptz NOT NULL,
  UNIQUE (tenant_id, user_id, turn_id, code),
  CONSTRAINT agent_results_ttl CHECK (expires_at = created_at + interval '30 minutes')
);
CREATE INDEX agent_results_expiry_idx ON df.agent_results (expires_at);
SELECT df.enable_tenant_rls('df.agent_results', 'SELECT, INSERT, DELETE');

-- 检索向量(10 §2.7)。可选:库里没有 pgvector 时跳过建表,此时 DF_EMBEDDING_PROVIDER 只能为 none(14 §10.2 Q1)。
DO $$
DECLARE v_schema text;
BEGIN
  SELECT n.nspname INTO v_schema
    FROM pg_extension AS e JOIN pg_namespace AS n ON n.oid = e.extnamespace
   WHERE e.extname = 'vector';
  IF v_schema IS NULL THEN
    RAISE NOTICE '未安装 pgvector:跳过 df.ai_embeddings,DF_EMBEDDING_PROVIDER 只能为 none';
    RETURN;
  END IF;
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO df_app', v_schema);
  EXECUTE format($ddl$
    CREATE TABLE df.ai_embeddings (
      tenant_id   uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
      kind        text NOT NULL CHECK (kind IN ('dataset','column','metric','dimension','verified_query')),
      ref         text NOT NULL,                       -- 数据集 id、列 id、指标 key、<模型>.<维度>、问答 id
      model       text NOT NULL,                       -- 如 fake-embed-v1
      dim         integer NOT NULL CHECK (dim BETWEEN 1 AND 4096),
      text_hash   bytea NOT NULL CHECK (octet_length(text_hash) = 32),   -- 被索引文本的 SHA-256;变了才重算
      embedding   %I.vector NOT NULL,
      updated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
      PRIMARY KEY (tenant_id, kind, ref, model),
      CONSTRAINT ai_embeddings_dim CHECK (%I.vector_dims(embedding) = dim)
    )$ddl$, v_schema, v_schema);
  PERFORM df.enable_tenant_rls('df.ai_embeddings', 'SELECT, INSERT, UPDATE, DELETE');
END $$;
