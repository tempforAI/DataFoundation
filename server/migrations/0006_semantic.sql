-- 0006_semantic.sql:语义与面板域(09、11 §4.7–§4.8、13 §6.16)。
CREATE TABLE df.semantic_drafts (
  tenant_id   uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,   -- 每租户至多一份
  base_seq    integer NOT NULL CHECK (base_seq >= 0),       -- 基于哪个版本;0 = 尚无发布版本
  doc         jsonb NOT NULL CHECK (jsonb_typeof(doc) = 'object'),   -- 语义文档(09 §3.5 结构;键 semantic_models、metrics、settings)
  updated_by  uuid,
  updated_at  timestamptz NOT NULL DEFAULT clock_timestamp()   -- 写请求带 if_updated_at 比对(409 semantic_draft_changed)
);
SELECT df.enable_tenant_rls('df.semantic_drafts', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.semantic_releases (
  tenant_id   uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  seq         integer NOT NULL CHECK (seq >= 1),            -- 第一次发布为 1,之后 = 最新 + 1
  doc         jsonb NOT NULL CHECK (jsonb_typeof(doc) = 'object'),
  changes     jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(changes) = 'array'),   -- [{entity,op,model,key,fields}]
  note        text NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  source      text NOT NULL CHECK (source IN ('ui','import','template','rollback')),   -- ai 拟定由人发布时记 ui(09 §3.6)
  actor_id    uuid NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, seq)
);
SELECT df.enable_tenant_rls('df.semantic_releases', 'SELECT, INSERT');   -- 只增

CREATE TABLE df.semantic_trials (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  draft_updated_at  timestamptz NOT NULL,                   -- 试算时草稿的 updated_at(判断结果是否过时)
  metric_key        text NOT NULL,
  value             jsonb,                                  -- 近 90 天总值;null = 无数据
  duration_ms       integer,
  error_code        text NOT NULL DEFAULT '',               -- 网关错误码(trial_failed 时)
  actor_id          uuid,
  created_at        timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX semantic_trials_metric_idx ON df.semantic_trials (tenant_id, metric_key, created_at DESC);
SELECT df.enable_tenant_rls('df.semantic_trials', 'SELECT, INSERT, DELETE');

CREATE TABLE df.dashboards (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  title        text NOT NULL CHECK (length(title) BETWEEN 1 AND 30),
  description  text NOT NULL DEFAULT '' CHECK (length(description) <= 200),
  spec         jsonb NOT NULL CHECK ((spec->>'format') = '1' AND jsonb_typeof(spec->'widgets') = 'array'),   -- 09 §6.1;卡片只能是指标查询
  origin       text NOT NULL DEFAULT 'ui' CHECK (origin IN ('ui','ai_draft','draft_package')),
  owner_id     uuid NOT NULL,
  version      integer NOT NULL DEFAULT 1 CHECK (version >= 1),   -- 乐观锁
  created_by   uuid,
  created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_by   uuid,
  updated_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id)
);
CREATE INDEX dashboards_owner_idx ON df.dashboards (tenant_id, owner_id);
SELECT df.enable_tenant_rls('df.dashboards', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.dashboard_subscriptions (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  dashboard_id  uuid NOT NULL,
  user_id       uuid NOT NULL,                              -- 订阅人 = 创建人(只能订阅给自己)
  frequency     text NOT NULL CHECK (frequency IN ('weekly','monthly')),
  weekday       smallint CHECK (weekday BETWEEN 1 AND 7),   -- 1 = 周一
  monthday      smallint CHECK (monthday BETWEEN 1 AND 28),
  send_time     time NOT NULL,                              -- 业务时区
  content       text NOT NULL DEFAULT 'digest' CHECK (content IN ('digest')),   -- 整页要点 + 链接
  channel       text NOT NULL DEFAULT 'df' CHECK (channel IN ('df','zens_notify')),   -- zens_notify 需要 notify.send 范围(期三)
  enabled       boolean NOT NULL DEFAULT true,
  next_run_at   timestamptz,
  last_sent_at  timestamptz,
  last_status   text NOT NULL DEFAULT '' CHECK (last_status IN ('','sent','failed','skipped')),
  last_error    text NOT NULL DEFAULT '' CHECK (length(last_error) <= 500),
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, dashboard_id, user_id),
  FOREIGN KEY (tenant_id, dashboard_id) REFERENCES df.dashboards (tenant_id, id) ON DELETE CASCADE,
  CONSTRAINT dashboard_subscriptions_day CHECK (
    (frequency = 'weekly' AND weekday IS NOT NULL AND monthday IS NULL)
    OR (frequency = 'monthly' AND monthday IS NOT NULL AND weekday IS NULL))
);
CREATE INDEX dashboard_subscriptions_due_idx ON df.dashboard_subscriptions (next_run_at) WHERE enabled;
SELECT df.enable_tenant_rls('df.dashboard_subscriptions', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.draft_packages (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  owner_id      uuid NOT NULL,                              -- 提问人;他人打开按「不存在或已失效」
  kind          text NOT NULL CHECK (kind IN ('metric','dashboard')),
  content       jsonb NOT NULL CHECK (jsonb_typeof(content) = 'object'),   -- 待放入草稿的语义改动与指标 / 面板规格
  checks        jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(checks) = 'object'),   -- 校验结果(阻止项、提示项)
  trial_result  jsonb,                                      -- 试算结果
  turn_id       uuid NOT NULL,                              -- 令牌 trn
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at    timestamptz NOT NULL,
  consumed_at   timestamptz,                                -- 放入草稿或保存为面板后置值,之后不能再用
  CONSTRAINT draft_packages_ttl CHECK (expires_at <= created_at + interval '30 minutes')
);
CREATE INDEX draft_packages_expiry_idx ON df.draft_packages (expires_at);
SELECT df.enable_tenant_rls('df.draft_packages', 'SELECT, INSERT, UPDATE, DELETE');
