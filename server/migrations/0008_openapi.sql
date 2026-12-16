-- 0008_openapi.sql:数据服务域(02 §6、13 §6.18、15 T-12)。
CREATE TABLE df.data_apis (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id              uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  key                    text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_-]{1,63}$'),   -- 调用路径段:/open/v1/apis/<key>/query
  name                   text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
  description            text NOT NULL DEFAULT '' CHECK (length(description) <= 500),
  kind                   text NOT NULL CHECK (kind IN ('metric_query','fixed_query')),
  definition             jsonb NOT NULL CHECK (jsonb_typeof(definition) = 'object'),
                         -- metric_query:{"query": 09 §4.1 结构, 可含 {{参数}} 占位};fixed_query:{"sql": 一条只读 SELECT, 参数以 :名 占位}
  params                 jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(params) = 'array'),
                         -- [{"name","type":"string|integer|number|boolean|date","required","enum","minimum","maximum","max_length","default","label"}]
  page_size_max          integer NOT NULL DEFAULT 10000 CHECK (page_size_max BETWEEN 1 AND 10000),   -- 02 §10
  rate_limit_per_minute  integer CHECK (rate_limit_per_minute IS NULL OR rate_limit_per_minute BETWEEN 1 AND 6000),   -- 空 = 跟随应用
  status                 text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','offline')),
  version                integer NOT NULL DEFAULT 1 CHECK (version >= 1),         -- 乐观锁与定义版本
  published_version      integer,                                                  -- 调用方看到的是这一版
  published_definition   jsonb,                                                    -- 发布时冻结的 definition + params
  published_at           timestamptz,
  owner_id               uuid NOT NULL,
  created_by             uuid,
  created_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, key),
  CONSTRAINT data_apis_published_shape CHECK (
    status <> 'published' OR (published_version IS NOT NULL AND published_definition IS NOT NULL AND published_at IS NOT NULL))
);
SELECT df.enable_tenant_rls('df.data_apis', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.apps (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id              uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  name                   text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
  description            text NOT NULL DEFAULT '' CHECK (length(description) <= 500),
  status                 text NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
  ip_allowlist           cidr[] NOT NULL DEFAULT '{}',        -- 空 = 不限来源(15 T-12 第 6 条)
  rate_limit_per_minute  integer NOT NULL DEFAULT 60 CHECK (rate_limit_per_minute BETWEEN 1 AND 6000),   -- 15 DV-17
  daily_row_limit        bigint NOT NULL DEFAULT 1000000 CHECK (daily_row_limit > 0),                   -- 15 DV-17
  owner_id               uuid NOT NULL,
  created_by             uuid,
  created_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, name)
);
SELECT df.enable_tenant_rls('df.apps', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.app_keys (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  app_id        uuid NOT NULL,
  key_prefix    text NOT NULL CHECK (key_prefix ~ '^[A-Za-z0-9_-]{8}$'),   -- 凭证 dfk_ 之后的前 8 个字符,供辨认
  key_hash      bytea NOT NULL UNIQUE CHECK (octet_length(key_hash) = 32),   -- 全局唯一例外(§1.3 第 7 条)
  status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
  expires_at    timestamptz,                                -- 空 = 不过期
  last_used_at  timestamptz,
  created_by    uuid,
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  revoked_by    uuid,
  revoked_at    timestamptz,
  UNIQUE (tenant_id, app_id, key_prefix),
  FOREIGN KEY (tenant_id, app_id) REFERENCES df.apps (tenant_id, id) ON DELETE CASCADE,
  CONSTRAINT app_keys_revoke_shape CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
);
SELECT df.enable_tenant_rls('df.app_keys', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.data_api_usage_daily (
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  day          date NOT NULL,                               -- 业务时区的日期
  app_id       uuid NOT NULL,                               -- 历史统计:不建外键
  data_api_id  uuid NOT NULL,
  calls        bigint NOT NULL DEFAULT 0,
  rows         bigint NOT NULL DEFAULT 0,
  bytes        bigint NOT NULL DEFAULT 0,
  errors       bigint NOT NULL DEFAULT 0,
  rejected     bigint NOT NULL DEFAULT 0,                   -- 被限流或配额拒绝的次数
  updated_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, day, app_id, data_api_id)
);
CREATE INDEX data_api_usage_daily_app_idx ON df.data_api_usage_daily (tenant_id, app_id, day);
SELECT df.enable_tenant_rls('df.data_api_usage_daily', 'SELECT, INSERT, UPDATE, DELETE');

-- 平台级操作五:凭应用凭证找租户(只返回有效凭证与启用的应用)。
CREATE FUNCTION df.resolve_app_key(p_key_hash bytea) RETURNS TABLE (tenant_id uuid, app_id uuid, key_id uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
  SELECT k.tenant_id, k.app_id, k.id
    FROM df.app_keys AS k
    JOIN df.apps AS a ON a.tenant_id = k.tenant_id AND a.id = k.app_id
    JOIN df.tenants AS t ON t.id = k.tenant_id
   WHERE k.key_hash = p_key_hash
     AND k.status = 'active'
     AND (k.expires_at IS NULL OR k.expires_at > clock_timestamp())
     AND a.status = 'active'
     AND t.status = 'active';
$$;
REVOKE ALL ON FUNCTION df.resolve_app_key(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.resolve_app_key(bytea) TO df_app;
