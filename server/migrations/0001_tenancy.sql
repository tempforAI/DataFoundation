-- 0001_tenancy.sql:平台与租户域。以 df_owner 执行(迁移执行器,§1.7)。
-- 第一步只做断言:df_app 由部署脚本预先创建(14 §2.4),属性不合格就让迁移失败,不自动修正。
DO $$
DECLARE r pg_roles%ROWTYPE;
BEGIN
  SELECT * INTO r FROM pg_roles WHERE rolname = 'df_app';
  IF NOT FOUND THEN
    RAISE EXCEPTION '角色 df_app 不存在:须由部署初始化脚本预先创建(14 §2.4)';
  END IF;
  IF r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb THEN
    RAISE EXCEPTION 'df_app 必须是 NOSUPERUSER、NOBYPASSRLS、NOCREATEROLE、NOCREATEDB';
  END IF;
  IF current_user = 'df_app' THEN
    RAISE EXCEPTION '迁移须以属主账号 df_owner 执行,不能用 df_app';
  END IF;
  -- 16 §4.3 第 3 条:运行期账号不得是主程序应用角色或其成员
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zens_app')
     AND pg_has_role('df_app', 'zens_app', 'MEMBER') THEN
    RAISE EXCEPTION 'df_app 不得是主程序角色 zens_app 的成员';
  END IF;
END $$;

CREATE SCHEMA IF NOT EXISTS df;
REVOKE ALL ON SCHEMA df FROM PUBLIC;
GRANT USAGE ON SCHEMA df TO df_app;

-- 跨分册复用的取值,只在这里定义一次(§1.8)
CREATE DOMAIN df.logical_type AS text CHECK (
  VALUE ~ '^(string|integer|decimal\(([1-9]|[12][0-9]|3[0-8]),([0-9]|[12][0-9]|3[0-8])\)|float|boolean|date|time|timestamp|timestamptz|json|binary|uuid|unknown)$'
  AND (VALUE NOT LIKE 'decimal(%' OR substring(VALUE FROM '^decimal\((\d+),')::int >= substring(VALUE FROM ',(\d+)\)$')::int));
  -- 06 §2.9:decimal(p,s) 要求 1 ≤ p ≤ 38、0 ≤ s ≤ p(§15 C32)
CREATE DOMAIN df.semantic_type AS text CHECK (VALUE IN ('money','quantity','percent','duration','time','level','category','person','org','place','code','name','phone','email','id_card','bank','text','file'));   -- 主程序契约§6.3 的 18 种,09 §2.6
CREATE DOMAIN df.sensitivity AS text CHECK (VALUE IN ('public','internal','masked','secret'));   -- 07 §9.2
GRANT USAGE ON DOMAIN df.logical_type, df.semantic_type, df.sensitivity TO df_app;

-- 为每张租户表生成标准行级安全策略与授权(§1.3 第 3 条)。只给迁移用。
CREATE FUNCTION df.enable_tenant_rls(p_table regclass, p_privileges text)
RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
BEGIN
  EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', p_table);
  EXECUTE format($f$CREATE POLICY tenant_isolation ON %s
                    USING (tenant_id = current_setting('app.tenant_id')::uuid)
                    WITH CHECK (tenant_id = current_setting('app.tenant_id')::uuid)$f$, p_table);
  IF p_privileges <> '' THEN
    EXECUTE format('GRANT %s ON %s TO df_app', p_privileges, p_table);
  END IF;
END $$;
REVOKE ALL ON FUNCTION df.enable_tenant_rls(regclass, text) FROM PUBLIC;

-- 咨询锁键(§1.10):名字 → bigint
CREATE FUNCTION df.advisory_key(p_name text) RETURNS bigint
LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path = pg_catalog AS $$ SELECT hashtextextended(p_name, 0) $$;
REVOKE ALL ON FUNCTION df.advisory_key(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.advisory_key(text) TO df_app;

-- 配对结果:每个部署一行(id 恒为 1)。客户端密钥不在这里,在 platform_secrets(name = 'zens_client_secret')。
CREATE TABLE df.zens_link (
  id                 smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  state              text NOT NULL DEFAULT 'unpaired'
                     CHECK (state IN ('unpaired','paired','incompatible','disabled','invalid_client')),
                     -- unpaired 未配对;paired 正常;incompatible 主程序回协议不兼容;disabled 主程序回 extension_disabled;invalid_client 客户端凭证失效需重新配对
  zens_url           text NOT NULL,                          -- 配对时的 DF_ZENS_URL(只协议、主机、端口)
  client_id          uuid,                                   -- 03 §4.3 PairResult.client_id
  issuer             text CHECK (issuer IS NULL OR issuer = 'zens'),   -- 03 §1.2:固定 zens
  protocol_version   text CHECK (protocol_version IS NULL OR protocol_version ~ '^[1-9][0-9]*\.(0|[1-9][0-9]*)$'),
  endpoints          jsonb,                                  -- PairResult.endpoints:token、jwks、userinfo、authorize_page、open_api 的路径
  timezone           text,                                   -- 主程序业务时区(IANA 名);组织快照或版本号里变了就更新(03 §13.9)
  scopes_requested   text[] NOT NULL DEFAULT '{}',
  scopes_allowed     text[] NOT NULL DEFAULT '{}',
  manifest           jsonb NOT NULL,                         -- 最近一次提交的清单(03 §3.1)
  base_url           text NOT NULL,                          -- 清单 base_url(= DF_CALLBACK_URL);变了须重新配对
  web_origin         text NOT NULL,                          -- 清单 web_origin(= DF_PUBLIC_URL);变了须重新配对
  manifest_warnings  text[] NOT NULL DEFAULT '{}',
  paired_at          timestamptz,
  secret_rotated_at  timestamptz,
  last_attempt_at    timestamptz,
  last_error_code    text NOT NULL DEFAULT '',               -- 最近一次配对或调用失败的错误码(如 callback_unreachable),不含地址与密钥
  last_error_detail  jsonb,                                  -- 只放 03 允许的 details(reason、status、category、problems)
  updated_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT zens_link_paired_shape CHECK (
    state = 'unpaired'
    OR (client_id IS NOT NULL AND issuer IS NOT NULL AND protocol_version IS NOT NULL
        AND endpoints IS NOT NULL AND timezone IS NOT NULL AND paired_at IS NOT NULL))
);
GRANT SELECT, INSERT, UPDATE ON df.zens_link TO df_app;

-- 主程序签名公钥(Ed25519,03 §2.3)。
CREATE TABLE df.zens_jwks_keys (
  kid           text PRIMARY KEY CHECK (kid ~ '^zk_[0-9]{8}_[0-9a-f]{8}$'),   -- 03 §1.2
  kty           text NOT NULL CHECK (kty = 'OKP'),
  crv           text NOT NULL CHECK (crv = 'Ed25519'),
  alg           text NOT NULL CHECK (alg = 'EdDSA'),
  x             text NOT NULL CHECK (x ~ '^[A-Za-z0-9_-]{43}$'),   -- 32 字节公钥的 base64url(无填充)
  fetched_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  absent_since  timestamptz                                  -- 最近一次取 JWKS 时已不在其中的时刻;此后不再用它验签
);
GRANT SELECT, INSERT, UPDATE, DELETE ON df.zens_jwks_keys TO df_app;

-- 平台级密封凭证(信封加密,06 §9.1;附加认证数据 = 'platform|<name>|<version>')。
CREATE TABLE df.platform_secrets (
  name         text PRIMARY KEY CHECK (name IN ('master_key_canary','zens_client_secret')),
  version      integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  alg          text NOT NULL DEFAULT 'A256GCM' CHECK (alg = 'A256GCM'),
  kek_id       integer NOT NULL CHECK (kek_id >= 1),        -- 密钥加密密钥序号(df/kek/v<序号>)
  wrapped_dek  bytea NOT NULL CHECK (octet_length(wrapped_dek) = 48),   -- 32 字节数据密钥 + 16 字节 GCM 标签
  dek_nonce    bytea NOT NULL CHECK (octet_length(dek_nonce) = 12),
  nonce        bytea NOT NULL CHECK (octet_length(nonce) = 12),
  ciphertext   bytea NOT NULL CHECK (octet_length(ciphertext) BETWEEN 17 AND 65536),
  updated_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT SELECT, INSERT, UPDATE ON df.platform_secrets TO df_app;

-- 统一登录临时事务(03 §13.7 第 3 步):浏览器 Cookie 里放随机事务号,库里只存其 SHA-256。
CREATE TABLE df.sso_login_states (
  txn_hash       bytea PRIMARY KEY CHECK (octet_length(txn_hash) = 32),
  state          text NOT NULL CHECK (state ~ '^[A-Za-z0-9_-]{22,128}$'),          -- ≥ 128 位随机
  nonce_hash     bytea NOT NULL CHECK (octet_length(nonce_hash) = 32),             -- 身份令牌的 nonce 比对其摘要
  code_verifier  text NOT NULL CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{43,128}$'), -- PKCE(RFC 7636)
  target_path    text NOT NULL CHECK (target_path ~ '^/app/'),                     -- 只接受站内 /app/ 路径(13 §3.1)
  created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at     timestamptz NOT NULL,
  CONSTRAINT sso_login_states_ttl CHECK (expires_at <= created_at + interval '10 minutes')
);
CREATE INDEX sso_login_states_expiry_idx ON df.sso_login_states (expires_at);
GRANT SELECT, INSERT, DELETE ON df.sso_login_states TO df_app;

-- 执行器心跳(14 §8.1)。
CREATE TABLE df.df_worker_heartbeats (
  worker_id     text PRIMARY KEY CHECK (length(worker_id) BETWEEN 3 AND 200),   -- 主机名:进程号:随机串(同 df_jobs.locked_by)
  host          text NOT NULL,
  role          text NOT NULL CHECK (role IN ('worker','embedded')),           -- embedded = 档 1 的 df-server 内嵌执行器
  version       text NOT NULL,
  started_at    timestamptz NOT NULL,
  beat_at       timestamptz NOT NULL,
  running_jobs  integer NOT NULL DEFAULT 0 CHECK (running_jobs >= 0)
);
GRANT SELECT, INSERT, UPDATE, DELETE ON df.df_worker_heartbeats TO df_app;

-- 租户。id 即主程序租户编号(02 §12)。
CREATE TABLE df.tenants (
  id                 uuid PRIMARY KEY,
  name               text NOT NULL DEFAULT '' CHECK (length(name) <= 100),         -- 主程序租户名(安装清单的 tenant_name)
  status             text NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
  suspended_reason   text NOT NULL DEFAULT ''
                     CHECK (suspended_reason IN ('','installation_disabled','installation_revoked','operator')),
  lake_enabled       boolean NOT NULL DEFAULT false,                               -- 档 2 且本租户开通湖仓(14 §3.3)
  lake_quota_bytes   bigint CHECK (lake_quota_bytes IS NULL OR lake_quota_bytes > 0),   -- NULL = 不限(单租户缺省,08 §4.9)
  file_quota_bytes   bigint CHECK (file_quota_bytes IS NULL OR file_quota_bytes > 0),
  lake_table_limit   integer NOT NULL DEFAULT 5000 CHECK (lake_table_limit > 0),   -- 08 §4.9
  lake_bytes_used    bigint NOT NULL DEFAULT 0 CHECK (lake_bytes_used >= 0),       -- ducklake_table_info 汇总,写任务后与每日维护后更新
  file_bytes_used    bigint NOT NULL DEFAULT 0 CHECK (file_bytes_used >= 0),
  lake_table_count   integer NOT NULL DEFAULT 0 CHECK (lake_table_count >= 0),
  usage_updated_at   timestamptz,
  policy_version     bigint NOT NULL DEFAULT 1 CHECK (policy_version >= 1),        -- 07 §12:影响取数判定的写入同事务加一
  org_authz_version  bigint NOT NULL DEFAULT 0 CHECK (org_authz_version >= 0),     -- 最近一次成功同步的主程序 authz_version
  org_synced_at      timestamptz,
  provisioned_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT tenants_suspend_shape CHECK ((status = 'suspended') = (suspended_reason <> ''))
);
ALTER TABLE df.tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_self ON df.tenants
  USING (id = current_setting('app.tenant_id')::uuid)
  WITH CHECK (id = current_setting('app.tenant_id')::uuid);
GRANT SELECT, INSERT, UPDATE ON df.tenants TO df_app;     -- 无 DELETE:删除租户只由 df_owner 做(§1.5)

CREATE TABLE df.tenant_settings (
  tenant_id     uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  query_limits  jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(query_limits) = 'object'),
                -- {"<渠道或 export>": {"timeout_seconds","max_rows","max_bytes","concurrency_per_member"}};只能低于 07 §24 的平台值,应用层校验
  updated_by    uuid,
  updated_at    timestamptz NOT NULL DEFAULT clock_timestamp()
);
SELECT df.enable_tenant_rls('df.tenant_settings', 'SELECT, INSERT, UPDATE');

CREATE TABLE df.tenant_egress_rules (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id   uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  kind        text NOT NULL CHECK (kind IN ('allow','restrict')),   -- allow 放行例外;restrict 只许连命中的地址(06 §10.4)
  host        text CHECK (host IS NULL OR host ~ '^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$'),
  cidr        cidr,
  note        text NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  expires_at  timestamptz,
  created_by  text NOT NULL CHECK (length(created_by) BETWEEN 1 AND 100),   -- 平台运营标识(df-admin 的 --operator)
  created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT tenant_egress_rules_target CHECK ((host IS NULL) <> (cidr IS NULL))
);
CREATE INDEX tenant_egress_rules_tenant_idx ON df.tenant_egress_rules (tenant_id, kind);
SELECT df.enable_tenant_rls('df.tenant_egress_rules', 'SELECT, INSERT, DELETE');

CREATE TABLE df.zens_installations (
  tenant_id           uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  installation_id     uuid NOT NULL,                 -- 令牌声明 iid
  service_account_id  uuid NOT NULL,                 -- 服务账号令牌的 sub
  ext_key             text NOT NULL DEFAULT 'df' CHECK (ext_key = 'df'),   -- 02 §12
  scopes              text[] NOT NULL DEFAULT '{}',  -- 安装当下批准的范围(缺 notify.send 等时页面说明影响,13 §6.25)
  status              text NOT NULL CHECK (status IN ('active','disabled','revoked')),
  tenant_name         text NOT NULL DEFAULT '',
  zens_updated_at     timestamptz,                   -- 主程序给的 updated_at
  synced_at           timestamptz NOT NULL DEFAULT clock_timestamp()
);
SELECT df.enable_tenant_rls('df.zens_installations', 'SELECT, INSERT, UPDATE');

-- 组织快照(07 §2.1;03 §7.3 OrgSnapshot)。整份替换:一个租户事务里删四张明细表再全量插入,并更新 org_snapshots 与 tenants.org_authz_version。
CREATE TABLE df.org_snapshots (
  tenant_id         uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  authz_version     bigint NOT NULL CHECK (authz_version >= 0),
  timezone          text NOT NULL,                  -- 快照里的业务时区;与 zens_link.timezone 不同即更新后者
  generated_at      timestamptz NOT NULL,           -- 主程序生成快照的时刻
  synced_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  member_count      integer NOT NULL DEFAULT 0,
  department_count  integer NOT NULL DEFAULT 0,
  role_count        integer NOT NULL DEFAULT 0,
  last_attempt_at   timestamptz,
  last_error_code   text NOT NULL DEFAULT ''        -- 最近一次同步失败的码(如 zens_unavailable);成功后清空
);
SELECT df.enable_tenant_rls('df.org_snapshots', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.org_departments (
  tenant_id  uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  id         uuid NOT NULL,
  parent_id  uuid,                                  -- 不建外键:快照整份替换
  name       text NOT NULL,
  code       text NOT NULL DEFAULT '',              -- 用户属性 dept_code 的来源(07 §8.2)
  leader_id  uuid,
  sort       integer NOT NULL DEFAULT 0,
  PRIMARY KEY (tenant_id, id)
);
CREATE INDEX org_departments_parent_idx ON df.org_departments (tenant_id, parent_id);
SELECT df.enable_tenant_rls('df.org_departments', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.org_roles (
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  key          text NOT NULL,                       -- 主程序角色 key(含预置 owner/admin/member)
  name         text NOT NULL,
  builtin      boolean NOT NULL DEFAULT false,
  description  text NOT NULL DEFAULT '',
  features     text[] NOT NULL DEFAULT '{}',        -- 主程序功能点(只作展示,不参与数据基座判定)
  PRIMARY KEY (tenant_id, key)
);
SELECT df.enable_tenant_rls('df.org_roles', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.org_members (
  tenant_id      uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  id             uuid NOT NULL,                     -- 主程序成员 id(代表令牌 sub)
  name           text NOT NULL,
  email          text NOT NULL DEFAULT '',
  status         text NOT NULL CHECK (status IN ('active','disabled')),
  identity       text NOT NULL CHECK (identity IN ('owner','admin','member')),   -- 账号身份;外部用户与服务账号不进快照(07 §2.2)
  department_id  uuid,
  PRIMARY KEY (tenant_id, id)
);
CREATE INDEX org_members_email_idx ON df.org_members (tenant_id, lower(email));   -- 用户属性 CSV 按邮箱导入(07 §8.2)
SELECT df.enable_tenant_rls('df.org_members', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.org_member_roles (
  tenant_id  uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  user_id    uuid NOT NULL,
  role_key   text NOT NULL,
  PRIMARY KEY (tenant_id, user_id, role_key),
  FOREIGN KEY (tenant_id, user_id) REFERENCES df.org_members (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, role_key) REFERENCES df.org_roles (tenant_id, key) ON DELETE CASCADE
);
CREATE INDEX org_member_roles_role_idx ON df.org_member_roles (tenant_id, role_key);
SELECT df.enable_tenant_rls('df.org_member_roles', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.zens_ontology_cache (
  tenant_id     uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  ontology_seq  bigint NOT NULL CHECK (ontology_seq >= 0),   -- 03 §7.3 GET /open/ontology 的 seq;0 = 主程序尚无发布版本
  doc           jsonb NOT NULL,                               -- 按服务账号权限裁剪后的本体文档
  fetched_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  checked_at    timestamptz NOT NULL DEFAULT clock_timestamp()  -- 最近一次比对版本号的时刻
);
SELECT df.enable_tenant_rls('df.zens_ontology_cache', 'SELECT, INSERT, UPDATE, DELETE');

-- 页面会话(13 §3.2;15 T-15):Cookie 里是 256 位随机数,库里只存 SHA-256。
CREATE TABLE df.web_sessions (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id            uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  user_id              uuid NOT NULL,
  token_hash           bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),   -- 全局唯一例外(§1.3 第 7 条)
  created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
  last_seen_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
  idle_expires_at      timestamptz NOT NULL,          -- 空闲 30 分钟(租户可缩短,15 DV-13)
  absolute_expires_at  timestamptz NOT NULL,          -- 绝对 8 小时(03 §13.7)
  member_checked_at    timestamptz NOT NULL DEFAULT clock_timestamp(),   -- 最近一次按组织快照核对成员仍启用(≤ 15 分钟一次)
  ended_at             timestamptz,
  end_reason           text CHECK (end_reason IN ('logout','idle','absolute','member_unavailable','tenant_suspended')),
  client_ip            inet,
  user_agent           text NOT NULL DEFAULT '' CHECK (length(user_agent) <= 300),
  CONSTRAINT web_sessions_end_shape CHECK ((ended_at IS NULL) = (end_reason IS NULL)),
  CONSTRAINT web_sessions_absolute_cap CHECK (absolute_expires_at <= created_at + interval '8 hours')
);
CREATE INDEX web_sessions_user_idx ON df.web_sessions (tenant_id, user_id) WHERE ended_at IS NULL;
SELECT df.enable_tenant_rls('df.web_sessions', 'SELECT, INSERT, UPDATE, DELETE');

-- jti 防重放(03 §13.1 第 9 条;11 §11)。插入冲突 = 重放 → 401。
CREATE TABLE df.zens_used_jti (
  tenant_id  uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  jti        uuid NOT NULL,
  purpose    text NOT NULL CHECK (purpose IN ('action','cancel','event')),   -- 令牌 pur
  exp        timestamptz NOT NULL,
  seen_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, jti)
);
CREATE INDEX zens_used_jti_exp_idx ON df.zens_used_jti (exp);
SELECT df.enable_tenant_rls('df.zens_used_jti', 'SELECT, INSERT, DELETE');

-- 租户级密封凭证(信封加密,06 §9.1、15 §4.3)。附加认证数据 = tenant_id | owner_id | version。
CREATE TABLE df.sealed_secrets (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  owner_kind   text NOT NULL CHECK (owner_kind IN ('source_credential','lake_catalog_password','action_params')),
  owner_id     uuid NOT NULL,                       -- 数据源 id / 租户 id / 动作运行 id
  version      integer NOT NULL DEFAULT 1 CHECK (version >= 1),   -- = credential_version(06 §9.2)
  alg          text NOT NULL DEFAULT 'A256GCM' CHECK (alg = 'A256GCM'),
  kek_id       integer NOT NULL CHECK (kek_id >= 1),
  wrapped_dek  bytea NOT NULL CHECK (octet_length(wrapped_dek) = 48),
  dek_nonce    bytea NOT NULL CHECK (octet_length(dek_nonce) = 12),
  nonce        bytea NOT NULL CHECK (octet_length(nonce) = 12),
  ciphertext   bytea NOT NULL CHECK (octet_length(ciphertext) BETWEEN 17 AND 262144),
  created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, owner_kind, owner_id)          -- 每个所属对象一条;删行即加密擦除(06 §3.7)
);
CREATE INDEX sealed_secrets_kek_idx ON df.sealed_secrets (tenant_id, kek_id);   -- credential_rewrap 按旧 kek_id 找
SELECT df.enable_tenant_rls('df.sealed_secrets', 'SELECT, INSERT, UPDATE, DELETE');

-- 租户 DuckLake 目录(08 §4.2–§4.7)。口令在 sealed_secrets(owner_kind = 'lake_catalog_password', owner_id = tenant_id)。
CREATE TABLE df.tenant_lake_catalogs (
  tenant_id                uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  metadata_schema          text NOT NULL CHECK (metadata_schema ~ '^lake_[0-9a-f]{32}$'),
  db_role                  text NOT NULL CHECK (db_role ~ '^df_lake_[0-9a-f]{32}$'),
  data_path                text NOT NULL CHECK (data_path ~ '^(/data/lake/[0-9a-f-]{36}/|s3://.+/[0-9a-f-]{36}/)$'),   -- 绝对路径且以 / 结尾(HC-36)
  storage                  text NOT NULL CHECK (storage IN ('local','s3')),
  encrypted                boolean NOT NULL DEFAULT false,      -- 对象存储时创建为 ENCRYPTED(08 §4.8)
  status                   text NOT NULL DEFAULT 'provisioning' CHECK (status IN ('provisioning','active','disabled')),
  expire_older_than        interval NOT NULL DEFAULT interval '7 days'
                           CHECK (expire_older_than BETWEEN interval '1 day' AND interval '90 days'),
  delete_older_than        interval NOT NULL DEFAULT interval '1 day' CHECK (delete_older_than >= interval '1 hour'),
  data_inlining_row_limit  integer NOT NULL DEFAULT 10 CHECK (data_inlining_row_limit BETWEEN 0 AND 100000),
  parquet_compression      text NOT NULL DEFAULT 'zstd' CHECK (parquet_compression IN ('zstd','snappy')),
  ducklake_format          text NOT NULL DEFAULT '1.1',
  provisioned_at           timestamptz,
  updated_at               timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT tenant_lake_catalogs_names CHECK (
        substr(metadata_schema, 6) = replace(tenant_id::text, '-', '')
    AND substr(db_role, 9)         = replace(tenant_id::text, '-', '')),
  CONSTRAINT tenant_lake_catalogs_path CHECK (strpos(data_path, tenant_id::text) > 0),
  CONSTRAINT tenant_lake_catalogs_encrypt CHECK (storage = 'local' OR encrypted)
);
SELECT df.enable_tenant_rls('df.tenant_lake_catalogs', 'SELECT, UPDATE');   -- 新建与删除由 df_owner(开通、删除租户)

-- 任务队列(08 §8.5)。入队与业务写入同事务;认领只经 df.claim_job。
CREATE TABLE df.df_jobs (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  kind             text NOT NULL,
  target_id        uuid,                            -- 挂靠的定义或对象(同步、模型、规则、映射、数据源、文件版本、导出…)
  payload          jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(payload) = 'object'),   -- 只放编号与非机密参数
  status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','done','failed','canceled')),
  priority         integer NOT NULL DEFAULT 0 CHECK (priority BETWEEN -100 AND 100),   -- 手动 10;维护 -10
  attempts         integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts     integer NOT NULL DEFAULT 4 CHECK (max_attempts BETWEEN 1 AND 20),
  run_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
  locked_by        text NOT NULL DEFAULT '',        -- 主机名:进程号:随机串
  locked_until     timestamptz,
  heartbeat_at     timestamptz,
  idempotency_key  text NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 1 AND 300),   -- 全局唯一;入队 ON CONFLICT DO NOTHING
  dedupe_key       text CHECK (dedupe_key IS NULL OR length(dedupe_key) <= 300),
  requested_by     uuid,                            -- 手动触发人(任务中心「我发起的」)
  progress         jsonb,                           -- {"done","total","unit"};没有就不给(13 §7.1 不伪造百分比)
  result           jsonb,                           -- 摘要(计数、快照号);详细在各运行表
  last_error       text NOT NULL DEFAULT '' CHECK (length(last_error) <= 500),   -- 脱敏、去空字符
  created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  started_at       timestamptz,
  finished_at      timestamptz,
  CONSTRAINT df_jobs_kind_check CHECK (kind IN (
    'sync_run','model_run','quality_check','ontology_mirror','lake_maintenance','sync_key_scan',
    'master_sync','source_discovery','source_health','file_ingest','file_snapshot_migrate',
    'action_expire','action_execute','credential_rewrap',                                   -- 08 §8.9 的 14 种
    'export_run','ai_catalog','ai_api_spec','ai_quality_suggest','ai_embed',               -- 导出与异步智能任务(13 §7.1、10 §6、10 §2.7)
    'subscription_send','audit_anchor','audit_verify','retention_cleanup')),               -- 订阅、审计锚定与校验、保留清理(15 T-21、14 §8.4)
  CONSTRAINT df_jobs_lock_shape CHECK (status <> 'running' OR (locked_by <> '' AND locked_until IS NOT NULL)),
  CONSTRAINT df_jobs_finished_shape CHECK ((status IN ('done','failed','canceled')) = (finished_at IS NOT NULL))
);
CREATE UNIQUE INDEX df_jobs_dedupe_uidx ON df.df_jobs (dedupe_key) WHERE status = 'pending';   -- 合并重复触发(08 §8.5)
CREATE INDEX df_jobs_due_idx ON df.df_jobs (priority DESC, run_at, id) WHERE status = 'pending';
CREATE INDEX df_jobs_lock_idx ON df.df_jobs (locked_until) WHERE status = 'running';
CREATE INDEX df_jobs_tenant_running_idx ON df.df_jobs (tenant_id) WHERE status = 'running';
CREATE INDEX df_jobs_target_idx ON df.df_jobs (tenant_id, target_id, created_at DESC);
CREATE INDEX df_jobs_requester_idx ON df.df_jobs (tenant_id, requested_by, created_at DESC) WHERE requested_by IS NOT NULL;
SELECT df.enable_tenant_rls('df.df_jobs', 'SELECT, INSERT, UPDATE, DELETE');

-- 平台级操作一:认领任务(08 §8.6)。只返回调度所需列。
CREATE FUNCTION df.claim_job(p_kinds text[], p_tenant_running_limit integer, p_locked_by text)
RETURNS TABLE (id uuid, tenant_id uuid, kind text, target_id uuid, payload jsonb, attempts integer, max_attempts integer)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
  WITH cand AS (
    SELECT j.id
      FROM df.df_jobs AS j
      JOIN df.tenants AS t ON t.id = j.tenant_id AND t.status = 'active'
     WHERE j.kind = ANY (p_kinds)
       AND ((j.status = 'pending' AND j.run_at <= clock_timestamp())
         OR (j.status = 'running' AND j.locked_until < clock_timestamp()))
       AND (SELECT count(*) FROM df.df_jobs AS r
             WHERE r.tenant_id = j.tenant_id AND r.status = 'running'
               AND r.locked_until >= clock_timestamp()) < p_tenant_running_limit
     ORDER BY j.priority DESC, j.run_at, j.id
     LIMIT 1
     FOR UPDATE OF j SKIP LOCKED)
  UPDATE df.df_jobs AS j
     SET status = 'running', attempts = j.attempts + 1, locked_by = p_locked_by,
         locked_until = clock_timestamp() + interval '2 minutes', heartbeat_at = clock_timestamp(),
         started_at = coalesce(j.started_at, clock_timestamp()), updated_at = clock_timestamp()
    FROM cand
   WHERE j.id = cand.id
  RETURNING j.id, j.tenant_id, j.kind, j.target_id, j.payload, j.attempts, j.max_attempts;
$$;
REVOKE ALL ON FUNCTION df.claim_job(text[], integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.claim_job(text[], integer, text) TO df_app;

-- 平台级操作二:进程启动时把本机遗留的 running 任务放回(08 §8.8;attempts 不回退)。
CREATE FUNCTION df.release_host_jobs(p_host text) RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
  WITH r AS (
    UPDATE df.df_jobs
       SET status = 'pending', locked_by = '', locked_until = NULL, updated_at = clock_timestamp()
     WHERE status = 'running' AND split_part(locked_by, ':', 1) = p_host
    RETURNING 1)
  SELECT count(*)::integer FROM r;
$$;
REVOKE ALL ON FUNCTION df.release_host_jobs(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.release_host_jobs(text) TO df_app;

-- 平台级操作三:列出租户(后台循环用)。
CREATE FUNCTION df.list_tenants() RETURNS TABLE (id uuid, status text, lake_enabled boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, df AS $$
  SELECT t.id, t.status, t.lake_enabled FROM df.tenants AS t ORDER BY t.id;
$$;
REVOKE ALL ON FUNCTION df.list_tenants() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.list_tenants() TO df_app;

-- 平台级操作四:凭会话 Cookie 找租户(只返回有效会话)。
CREATE FUNCTION df.resolve_session(p_token_hash bytea) RETURNS TABLE (tenant_id uuid, session_id uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
  SELECT s.tenant_id, s.id
    FROM df.web_sessions AS s
   WHERE s.token_hash = p_token_hash
     AND s.ended_at IS NULL
     AND s.idle_expires_at > clock_timestamp()
     AND s.absolute_expires_at > clock_timestamp();
$$;
REVOKE ALL ON FUNCTION df.resolve_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.resolve_session(bytea) TO df_app;

CREATE TABLE df.notifications (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  user_id        uuid NOT NULL,                     -- 收件人(主程序成员 id)
  kind           text NOT NULL CHECK (kind IN ('schema_drift','quality_alert','quality_recovered','job_failed',
                                               'subscription','export_ready','system')),
  title          text NOT NULL CHECK (length(title) BETWEEN 1 AND 100),
  body           text NOT NULL DEFAULT '' CHECK (length(body) <= 2000),
  link           text NOT NULL DEFAULT '' CHECK (link = '' OR link ~ '^/app/'),   -- 站内路径
  ref_type       text NOT NULL DEFAULT '',
  ref_id         text NOT NULL DEFAULT '',
  dedupe_key     text,                              -- 同一规则每小时最多一条(08 §10.5):quality:<规则 id>:<YYYYMMDDHH>
  zens_delivery  text NOT NULL DEFAULT 'none' CHECK (zens_delivery IN ('none','pending','sent','failed')),   -- 期三经主程序 notify 投递
  read_at        timestamptz,
  created_at     timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX notifications_inbox_idx ON df.notifications (tenant_id, user_id, created_at DESC);
CREATE INDEX notifications_unread_idx ON df.notifications (tenant_id, user_id) WHERE read_at IS NULL;
CREATE UNIQUE INDEX notifications_dedupe_uidx ON df.notifications (tenant_id, user_id, dedupe_key) WHERE dedupe_key IS NOT NULL;
SELECT df.enable_tenant_rls('df.notifications', 'SELECT, INSERT, UPDATE, DELETE');

-- 导出(13 §6.9 第 5 条、§7.11;15 T-27、DV-22)。下载令牌 256 位随机,只存摘要;一次性、10 分钟、只给发起人。
CREATE TABLE df.exports (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id            uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  requested_by         uuid NOT NULL,
  kind                 text NOT NULL CHECK (kind IN ('query','audit_access','audit_operations','master_sync_problems')),
  format               text NOT NULL CHECK (format IN ('csv','xlsx')),
  spec                 jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),   -- query:{sql,limits};审计:筛选条件;问题清单:{run_id}
  status               text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','canceled')),
  job_id               uuid,
  row_count            bigint,
  byte_size            bigint,
  truncated            boolean NOT NULL DEFAULT false,       -- 超过 1,000,000 行或 1 GiB(07 §24)
  file_path            text CHECK (file_path IS NULL OR file_path ~ '^incoming/[0-9a-f-]{36}/exports/[A-Za-z0-9_-]{22,64}\.(csv|xlsx)$'),
  file_sha256          text CHECK (file_sha256 IS NULL OR file_sha256 ~ '^[0-9a-f]{64}$'),
  download_token_hash  bytea CHECK (download_token_hash IS NULL OR octet_length(download_token_hash) = 32),
  download_expires_at  timestamptz,
  downloaded_at        timestamptz,
  file_deleted_at      timestamptz,
  error_code           text NOT NULL DEFAULT '',
  error_message        text NOT NULL DEFAULT '' CHECK (length(error_message) <= 500),
  request_id           uuid,
  created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at          timestamptz,
  CONSTRAINT exports_download_ttl CHECK (download_expires_at IS NULL OR finished_at IS NULL
                                         OR download_expires_at <= finished_at + interval '24 hours 10 minutes')   -- 文件 24 小时后删,链接最长 10 分钟
);
CREATE INDEX exports_requester_idx ON df.exports (tenant_id, requested_by, created_at DESC);
SELECT df.enable_tenant_rls('df.exports', 'SELECT, INSERT, UPDATE, DELETE');
