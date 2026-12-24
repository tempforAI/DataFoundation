-- 0003_policy.sql:权限域(07 第一部分)。
CREATE TABLE df.feature_grants (
  tenant_id   uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  role_key    text NOT NULL CHECK (role_key NOT IN ('owner','external')),   -- 所有者隐含全部、不写行;外部用户不是主体(07 §2.2、§3.2)
  features    text[] NOT NULL DEFAULT '{}' CHECK (features <@ ARRAY[
                'df.catalog.view','df.sql.use','df.source.manage','df.dataset.manage','df.action.manage',
                'df.master_sync.manage','df.policy.manage','df.audit.view','df.settings.manage','df.pipeline.manage',
                'df.metric.manage','df.dashboard.create','df.metric.certify','df.ask.use','df.ask.curate','df.api.manage']::text[]),   -- 07 §3.1 的 16 个
  updated_by  uuid,
  updated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, role_key)
);
SELECT df.enable_tenant_rls('df.feature_grants', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.grants (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  subject_type    text NOT NULL CHECK (subject_type IN ('role','department','department_tree','member','everyone','app')),
  subject_ref     text,                                         -- 角色 key / 部门 id / 成员 id / 应用 id;everyone 为空
  resource_type   text NOT NULL CHECK (resource_type IN ('all','space','source','dataset','metric','dashboard','data_api','action')),
  resource_ref    text,                                         -- 空间 key、指标 key,其余为 id 的字符串形式;all 为空(07 §4.1、§5.1)
  actions         text[] NOT NULL CHECK (cardinality(actions) BETWEEN 1 AND 5
                                         AND actions <@ ARRAY['discover','query','export','write','manage']::text[]),   -- 保存时已补齐隐含动作
  row_filter      jsonb,                                        -- 07 §6 的条件树;NULL = 不限行
  column_default  text NOT NULL DEFAULT 'by_sensitivity' CHECK (column_default IN ('by_sensitivity','visible')),
  column_rules    jsonb CHECK (column_rules IS NULL OR jsonb_typeof(column_rules) = 'object'),   -- {"<dataset_columns.id>": "visible|mask|hidden"}
  channels        text[] CHECK (channels IS NULL
                                OR (cardinality(channels) >= 1
                                    AND channels <@ ARRAY['web','sql','agent','dashboard','open_api']::text[])),   -- NULL = 全部适用渠道
  valid_from      timestamptz,                                  -- 含起点
  valid_until     timestamptz,                                  -- 不含终点
  note            text NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version         integer NOT NULL DEFAULT 1 CHECK (version >= 1),   -- 乐观锁(409 version_conflict)
  created_by      uuid,                                         -- 系统写入的种子授权为空
  created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_by      uuid,
  updated_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT grants_subject_shape CHECK ((subject_type = 'everyone') = (subject_ref IS NULL)),
  CONSTRAINT grants_no_external CHECK (NOT (subject_type = 'role' AND subject_ref = 'external')),   -- 07 §2.2
  CONSTRAINT grants_resource_shape CHECK ((resource_type = 'all') = (resource_ref IS NULL)),
  CONSTRAINT grants_row_filter_scope CHECK (row_filter IS NULL
                                            OR (resource_type = 'dataset' AND actions && ARRAY['query','export']::text[])),
  CONSTRAINT grants_column_rules_scope CHECK (column_rules IS NULL OR resource_type = 'dataset'),
  CONSTRAINT grants_column_default_scope CHECK (column_default = 'by_sensitivity' OR resource_type IN ('all','space','dataset')),
  CONSTRAINT grants_app_channels CHECK (subject_type <> 'app' OR channels IS NULL OR channels = ARRAY['open_api']::text[]),
  CONSTRAINT grants_member_channels CHECK (subject_type = 'app' OR channels IS NULL
                                           OR NOT (channels @> ARRAY['open_api']::text[])),
  CONSTRAINT grants_validity CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_from < valid_until)
);
CREATE INDEX grants_resource_idx ON df.grants (tenant_id, resource_type, resource_ref);
CREATE INDEX grants_subject_idx ON df.grants (tenant_id, subject_type, subject_ref);
SELECT df.enable_tenant_rls('df.grants', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.user_attributes (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  key           text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,62}$'),
  label         text NOT NULL CHECK (length(label) BETWEEN 1 AND 50),
  value_type    text NOT NULL CHECK (value_type IN ('string','number','date','boolean')),
  multi         boolean NOT NULL DEFAULT false,
  source        text NOT NULL CHECK (source IN ('manual','import','dept_code','dept_map')),
  dept_map      jsonb CHECK (dept_map IS NULL OR jsonb_typeof(dept_map) = 'object'),   -- {"<部门 id>": [值…]}
  inherit_down  boolean NOT NULL DEFAULT true,                  -- 仅 dept_map:沿上级找最近一个有映射的部门
  description   text NOT NULL DEFAULT '' CHECK (length(description) <= 200),
  created_by    uuid,
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_by    uuid,
  updated_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, key),
  CONSTRAINT user_attributes_dept_map_shape CHECK ((source = 'dept_map') = (dept_map IS NOT NULL))
);
SELECT df.enable_tenant_rls('df.user_attributes', 'SELECT, INSERT, UPDATE, DELETE');

CREATE TABLE df.user_attribute_values (
  tenant_id     uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  attribute_id  uuid NOT NULL,
  user_id       uuid NOT NULL,                                  -- 主程序成员 id(不建外键:快照整份替换)
  value_list    jsonb NOT NULL CHECK (jsonb_typeof(value_list) = 'array'
                                      AND jsonb_array_length(value_list) BETWEEN 1 AND 100),   -- 单值属性也存成一元素数组
  source        text NOT NULL CHECK (source IN ('manual','import')),
  orphaned_at   timestamptz,                                    -- 成员离开快照的时刻;30 天后删除
  updated_by    uuid,
  updated_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, attribute_id, user_id),
  FOREIGN KEY (tenant_id, attribute_id) REFERENCES df.user_attributes (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX user_attribute_values_user_idx ON df.user_attribute_values (tenant_id, user_id);
SELECT df.enable_tenant_rls('df.user_attribute_values', 'SELECT, INSERT, UPDATE, DELETE');
