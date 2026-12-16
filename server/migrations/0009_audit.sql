-- 0009_audit.sql:审计域(07 §26、15 T-21)。
-- 锚定要按「每租户、按顺序」对新增行求链式摘要:UUID 无序,另用单调序列 seq 定序。
CREATE SEQUENCE df.access_log_seq;
CREATE SEQUENCE df.audit_log_seq;
GRANT USAGE ON SEQUENCE df.access_log_seq, df.audit_log_seq TO df_app;

CREATE TABLE df.access_log (
  id               uuid NOT NULL DEFAULT gen_random_uuid(),
  seq              bigint NOT NULL DEFAULT nextval('df.access_log_seq'),
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  occurred_at      timestamptz NOT NULL DEFAULT clock_timestamp(),   -- 开始时刻(分区键)
  duration_ms      integer NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
  request_id       uuid NOT NULL,                            -- 本系统生成的请求编号(= 响应头 X-Request-ID)
  zens_request_id  text NOT NULL DEFAULT '' CHECK (length(zens_request_id) <= 100),   -- 智能体渠道:_meta zens/request_id
  query_id         uuid,                                     -- 网关查询编号(取消用)
  channel          text NOT NULL CHECK (channel IN ('web','sql','agent','dashboard','open_api','job')),
  origin           text NOT NULL CHECK (origin IN ('console','semantic','dashboard','agent_tool','open_api','ai_generated','preview')),
  purpose          text NOT NULL DEFAULT 'query' CHECK (purpose IN ('query','export')),
  principal_kind   text NOT NULL CHECK (principal_kind IN ('member','app','system')),
  principal_id     text NOT NULL,                            -- 成员 id / 应用 id / system
  principal_name   text NOT NULL DEFAULT '',                 -- 姓名或应用名的快照
  agent_turn_id    uuid,                                     -- 令牌 trn
  agent_tool       text NOT NULL DEFAULT '',                 -- 令牌 tcl
  agent_key        text NOT NULL DEFAULT '',                 -- _meta(只作审计)
  agent_version    integer,
  agent_trial      boolean,
  tool_arguments   jsonb,                                    -- 工具参数(超 4 KB 截断,11 §3.5)
  dashboard_id     uuid,
  widget_id        text NOT NULL DEFAULT '',
  data_api_id      uuid,
  export_id        uuid,
  sql_text         text NOT NULL DEFAULT '' CHECK (length(sql_text) <= 100000),   -- 原始 SQL;不存改写后全文
  sql_hash         text NOT NULL DEFAULT '' CHECK (sql_hash = '' OR sql_hash ~ '^[0-9a-f]{64}$'),
  rewritten_hash   text NOT NULL DEFAULT '' CHECK (rewritten_hash = '' OR rewritten_hash ~ '^[0-9a-f]{64}$'),
  datasets         jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(datasets) = 'array'),      -- [{id,name}]
  columns          jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(columns) = 'array'),       -- [{dataset,column,rule}]
  grants           jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(grants) = 'array'),        -- 参与的授权 id
  row_filters      jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(row_filters) = 'array'),   -- [{dataset,text}],不含变量代入值
  inherit          jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(inherit) = 'array'),       -- [{dataset,object,mode,size}]
  result_refs      jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(result_refs) = 'array'),   -- 07 §18.4
  metrics          jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(metrics) = 'array'),       -- 指标查询用到的指标 key
  rows_returned    bigint NOT NULL DEFAULT 0,
  bytes_returned   bigint NOT NULL DEFAULT 0,
  truncated        boolean NOT NULL DEFAULT false,
  truncated_by     text CHECK (truncated_by IN ('rows','bytes')),
  cache_hit        boolean NOT NULL DEFAULT false,           -- 指标查询命中缓存(09 §4.9)
  status           text NOT NULL CHECK (status IN ('ok','denied','rejected','error','timeout','cancelled')),
  error_code       text NOT NULL DEFAULT '',
  authz_version    bigint,
  policy_version   bigint,
  client_ip        inet,
  PRIMARY KEY (id, occurred_at)
) PARTITION BY RANGE (occurred_at);
CREATE INDEX access_log_tenant_time_idx ON df.access_log (tenant_id, occurred_at DESC);
CREATE INDEX access_log_principal_idx ON df.access_log (tenant_id, principal_id, occurred_at DESC);
CREATE INDEX access_log_turn_idx ON df.access_log (tenant_id, agent_turn_id) WHERE agent_turn_id IS NOT NULL;
CREATE INDEX access_log_request_idx ON df.access_log (tenant_id, request_id);
CREATE INDEX access_log_seq_idx ON df.access_log (tenant_id, seq);
SELECT df.enable_tenant_rls('df.access_log', 'SELECT, INSERT');   -- 只增;授权只在父表,分区不授权

-- 月分区维护(df_owner 执行,§1.5):分区按 UTC 月份切分,新建分区同样开 RLS 与标准策略(检查 a、b 覆盖分区)。
CREATE FUNCTION df.ensure_access_log_partitions(p_months_ahead integer DEFAULT 3)
RETURNS integer LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
DECLARE
  i      integer;
  n      integer := 0;
  lo     timestamptz;
  hi     timestamptz;
  part   text;
BEGIN
  FOR i IN 0..p_months_ahead LOOP
    lo   := (date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC') + make_interval(months => i)) AT TIME ZONE 'UTC';
    hi   := (date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC') + make_interval(months => i + 1)) AT TIME ZONE 'UTC';
    part := 'access_log_' || to_char(lo AT TIME ZONE 'UTC', 'YYYYMM');
    IF to_regclass('df.' || part) IS NULL THEN
      EXECUTE format('CREATE TABLE df.%I PARTITION OF df.access_log FOR VALUES FROM (%L) TO (%L)', part, lo, hi);
      PERFORM df.enable_tenant_rls(format('df.%I', part)::regclass, '');
      n := n + 1;
    END IF;
  END LOOP;
  RETURN n;
END $$;
REVOKE ALL ON FUNCTION df.ensure_access_log_partitions(integer) FROM PUBLIC;

-- 删除整月分区(df_owner 执行):上界不晚于截止时刻的分区整个删掉。
CREATE FUNCTION df.drop_access_log_partitions_before(p_cutoff timestamptz)
RETURNS integer LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
DECLARE
  r  record;
  n  integer := 0;
BEGIN
  FOR r IN
    SELECT c.relname
      FROM pg_inherits AS i
      JOIN pg_class AS c ON c.oid = i.inhrelid
     WHERE i.inhparent = 'df.access_log'::regclass
       AND c.relname ~ '^access_log_[0-9]{6}$'
       AND (to_date(substr(c.relname, 12), 'YYYYMM')::timestamp + interval '1 month') AT TIME ZONE 'UTC' <= p_cutoff
  LOOP
    EXECUTE format('DROP TABLE df.%I', r.relname);
    n := n + 1;
  END LOOP;
  RETURN n;
END $$;
REVOKE ALL ON FUNCTION df.drop_access_log_partitions_before(timestamptz) FROM PUBLIC;

-- 兜底默认分区:正常情况下永远为空;一旦有行即告警(维护任务没有提前建好分区)。
CREATE TABLE df.access_log_default PARTITION OF df.access_log DEFAULT;
SELECT df.enable_tenant_rls('df.access_log_default', '');
SELECT df.ensure_access_log_partitions(3);

CREATE TABLE df.audit_log (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  seq          bigint NOT NULL UNIQUE DEFAULT nextval('df.audit_log_seq'),
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  occurred_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  actor_kind   text NOT NULL CHECK (actor_kind IN ('member','app','system','operator')),   -- operator = 平台运营经 df-admin
  actor_id     text NOT NULL DEFAULT '',
  actor_name   text NOT NULL DEFAULT '',
  action       text NOT NULL CHECK (action ~ '^[a-z_]+(\.[a-z_]+)+$'),   -- source.create、grant.update、action.execute、egress.blocked…
  target_type  text NOT NULL DEFAULT '',
  target_id    text NOT NULL DEFAULT '',
  target_name  text NOT NULL DEFAULT '',
  before       jsonb,                                         -- 变更前整条(凭证只记「已修改」,15 §4.4)
  after        jsonb,
  detail       jsonb,
  outcome      text NOT NULL DEFAULT 'ok' CHECK (outcome IN ('ok','denied','error')),
  request_id   uuid,
  turn_id      uuid,
  client_ip    inet
);
CREATE INDEX audit_log_tenant_time_idx ON df.audit_log (tenant_id, occurred_at DESC);
CREATE INDEX audit_log_target_idx ON df.audit_log (tenant_id, target_type, target_id, occurred_at DESC);
CREATE INDEX audit_log_seq_idx ON df.audit_log (tenant_id, seq);
SELECT df.enable_tenant_rls('df.audit_log', 'SELECT, INSERT');   -- 只增

CREATE TABLE df.audit_anchors (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  log_kind     text NOT NULL CHECK (log_kind IN ('access','operation')),
  from_seq     bigint NOT NULL,
  to_seq       bigint NOT NULL,
  row_count    integer NOT NULL CHECK (row_count >= 1),
  digest       bytea NOT NULL CHECK (octet_length(digest) = 32),          -- SHA-256(prev_digest ‖ 本批各行规范化序列)
  prev_digest  bytea CHECK (prev_digest IS NULL OR octet_length(prev_digest) = 32),   -- 该租户该审计的上一批;首批为空
  anchored_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT audit_anchors_range CHECK (from_seq <= to_seq),
  UNIQUE (tenant_id, log_kind, to_seq)
);
SELECT df.enable_tenant_rls('df.audit_anchors', 'SELECT, INSERT');   -- 只增

CREATE TABLE df.audit_integrity_checks (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id            uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  checked_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
  status               text NOT NULL CHECK (status IN ('ok','mismatch','error')),
  anchors_checked      integer NOT NULL DEFAULT 0,
  first_bad_anchor_id  uuid,
  detail               jsonb
);
CREATE INDEX audit_integrity_checks_idx ON df.audit_integrity_checks (tenant_id, checked_at DESC);
SELECT df.enable_tenant_rls('df.audit_integrity_checks', 'SELECT, INSERT');   -- 只增
