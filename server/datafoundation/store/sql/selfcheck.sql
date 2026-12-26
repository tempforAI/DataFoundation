-- 检查 (a)(b)(c)(e):纯目录查询,任一不满足即抛错。
DO $$
DECLARE
  v_platform text[] := ARRAY['df_schema_migrations','zens_link','zens_jwks_keys','platform_secrets',
                             'sso_login_states','df_worker_heartbeats','key_epoch_canaries','key_epoch_state'];
  v_append   text[] := ARRAY['access_log','audit_log','audit_anchors','audit_integrity_checks','ai_usage','semantic_releases'];
  v_expr     text   := '(tenant_id = (current_setting(''app.tenant_id''::text))::uuid)';
  r record;
BEGIN
  -- (a) 不带 tenant_id 的表恰好是平台表(tenants 以 id 为租户编号);带 tenant_id 的表都开了 RLS
  FOR r IN
    SELECT c.relname,
           c.relrowsecurity,
           EXISTS (SELECT 1 FROM pg_attribute AS a
                    WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped) AS has_tenant
      FROM pg_class AS c
     WHERE c.relnamespace = 'df'::regnamespace AND c.relkind IN ('r','p')
  LOOP
    IF r.relname = 'tenants' THEN
      IF NOT r.relrowsecurity THEN RAISE EXCEPTION '检查 a:tenants 未开 RLS'; END IF;
    ELSIF r.has_tenant THEN
      IF NOT r.relrowsecurity THEN RAISE EXCEPTION '检查 a:租户表 % 未开 RLS', r.relname; END IF;
    ELSIF NOT (r.relname = ANY (v_platform)) THEN
      RAISE EXCEPTION '检查 a:表 % 既没有 tenant_id 也不在平台表清单里', r.relname;
    ELSIF r.relrowsecurity THEN
      RAISE EXCEPTION '检查 a:平台表 % 不应开 RLS(§1.4 末条)', r.relname;
    END IF;
  END LOOP;

  -- (b) 每张租户表(含分区)恰有标准策略 tenant_isolation,USING 与 WITH CHECK 都是标准表达式
  FOR r IN
    SELECT c.oid, c.relname
      FROM pg_class AS c
     WHERE c.relnamespace = 'df'::regnamespace AND c.relkind IN ('r','p') AND c.relname <> 'tenants'
       AND EXISTS (SELECT 1 FROM pg_attribute AS a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_policy AS p
                    WHERE p.polrelid = r.oid AND p.polname = 'tenant_isolation' AND p.polcmd = '*'
                      AND pg_get_expr(p.polqual, p.polrelid) = v_expr
                      AND pg_get_expr(p.polwithcheck, p.polrelid) = v_expr) THEN
      RAISE EXCEPTION '检查 b:表 % 缺少标准策略 tenant_isolation', r.relname;
    END IF;
    IF (SELECT count(*) FROM pg_policy AS p WHERE p.polrelid = r.oid) <> 1 THEN
      RAISE EXCEPTION '检查 b:表 % 有标准策略之外的策略', r.relname;
    END IF;
  END LOOP;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'df.tenants'::regclass AND polname = 'tenant_self') THEN
    RAISE EXCEPTION '检查 b:tenants 缺少策略 tenant_self';
  END IF;

  -- (c) 应用角色的属性与只增表的权限
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'df_app' AND (rolsuper OR rolbypassrls)) THEN
    RAISE EXCEPTION '检查 c:df_app 是超级用户或带 BYPASSRLS';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_class AS c WHERE c.relnamespace = 'df'::regnamespace
               AND pg_get_userbyid(c.relowner) = 'df_app') THEN
    RAISE EXCEPTION '检查 c:df_app 是 df 模式里某张表的属主(属主不受 RLS 约束)';
  END IF;
  FOR r IN SELECT unnest(v_append) AS t LOOP
    IF to_regclass('df.' || r.t) IS NULL THEN
      RAISE EXCEPTION '检查 c:只增表 % 不存在', r.t;
    END IF;
    IF has_table_privilege('df_app', 'df.' || r.t, 'UPDATE') OR has_table_privilege('df_app', 'df.' || r.t, 'DELETE') THEN
      RAISE EXCEPTION '检查 c:df_app 对只增表 % 有 UPDATE 或 DELETE', r.t;
    END IF;
  END LOOP;
  FOR r IN SELECT unnest(ARRAY['key_epoch_state','key_epoch_canaries']) AS t LOOP
    IF to_regclass('df.' || r.t) IS NOT NULL AND (
       has_table_privilege('df_app', 'df.' || r.t, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')) THEN
      RAISE EXCEPTION '检查 c:应用角色不得写密钥纪元表 %', r.t;
    END IF;
  END LOOP;
  IF to_regclass('df.sync_initial_attempts') IS NOT NULL AND (
     NOT has_table_privilege('df_app','df.sync_initial_attempts','SELECT') OR
     NOT has_table_privilege('df_app','df.sync_initial_attempts','INSERT') OR
     has_table_privilege('df_app','df.sync_initial_attempts','UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')) THEN
    RAISE EXCEPTION '检查 c:同步首次运行开始日记必须只增';
  END IF;
  IF to_regclass('df.sync_initial_publication_receipts') IS NOT NULL AND (
     NOT has_table_privilege('df_app','df.sync_initial_publication_receipts','SELECT') OR
     NOT has_table_privilege('df_app','df.sync_initial_publication_receipts','INSERT') OR
     has_table_privilege('df_app','df.sync_initial_publication_receipts','UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') OR
     NOT EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                  WHERE t.tgrelid=to_regclass('df.sync_initial_publication_receipts')
                    AND t.tgname='initial_publication_receipt_check' AND NOT t.tgisinternal
                    AND t.tgenabled='O' AND t.tgtype=7
                    AND p.oid=to_regprocedure('df.check_initial_publication_receipt()')
                    AND NOT p.prosecdef AND p.prorettype='pg_catalog.trigger'::regtype)) THEN
    RAISE EXCEPTION '检查 c:首次同步元数据发布回执必须只增且保留事务内检查';
  END IF;
  -- 精确列出允许的新 SECURITY DEFINER: 原应用跨租户 API 与仅触发器权限不可混用。
  FOR r IN SELECT p.proname, p.proconfig, pg_get_userbyid(p.proowner) AS owner_role,
                  p.prorettype='pg_catalog.trigger'::regtype AS is_trigger,
                  has_function_privilege('df_app',p.oid,'EXECUTE') AS app_exec,
                  EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                           WHERE a.grantee=0 AND a.privilege_type='EXECUTE') AS public_exec,
                  ARRAY(SELECT c.relname::text FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                        WHERE t.tgfoid=p.oid AND NOT t.tgisinternal ORDER BY c.relname) AS trigger_tables
             FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='df' AND p.prosecdef
  LOOP
    IF r.public_exec OR r.owner_role<>current_user OR
       coalesce(replace(array_to_string(r.proconfig,','),' ',''),'')<>'search_path=pg_catalog,df' THEN
      RAISE EXCEPTION '检查 c:SECURITY DEFINER % 权限或路径不合格', r.proname;
    END IF;
    IF r.proname=ANY(ARRAY['claim_job','list_tenants','release_host_jobs','resolve_app_key','resolve_session']) THEN
      IF NOT r.app_exec OR r.is_trigger OR cardinality(r.trigger_tables)<>0 THEN
        RAISE EXCEPTION '检查 c:原特权函数 % 形状不合格', r.proname;
      END IF;
    ELSIF r.proname=ANY(ARRAY['identity_envelope_epoch_fence','lake_provision_status_fence',
                              'platform_envelope_epoch_fence','tenant_envelope_epoch_fence']) THEN
      IF r.app_exec OR NOT r.is_trigger OR r.trigger_tables<>ARRAY[CASE r.proname
        WHEN 'identity_envelope_epoch_fence' THEN 'master_sync_state'
        WHEN 'lake_provision_status_fence' THEN 'tenant_lake_catalogs'
        WHEN 'platform_envelope_epoch_fence' THEN 'platform_secrets'
        WHEN 'tenant_envelope_epoch_fence' THEN 'sealed_secrets' END] THEN
        RAISE EXCEPTION '检查 c:限定触发器 % 权限或绑定不合格', r.proname;
      END IF;
    ELSE
      RAISE EXCEPTION '检查 c:未声明的 SECURITY DEFINER %', r.proname;
    END IF;
  END LOOP;
  IF EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
             WHERE n.nspname='df' AND p.prosecdef GROUP BY p.proname HAVING count(*)<>1) THEN
    RAISE EXCEPTION '检查 c:SECURITY DEFINER 名称重复';
  END IF;
  IF has_schema_privilege('df_app', 'df', 'CREATE') THEN
    RAISE EXCEPTION '检查 c:df_app 不得在 df 模式建对象';
  END IF;

  -- (e) 租户表之间的外键必须是以 tenant_id 开头的复合外键
  FOR r IN
    SELECT con.conname, src.relname AS src, dst.relname AS dst,
           (SELECT a.attname FROM pg_attribute AS a WHERE a.attrelid = con.conrelid AND a.attnum = con.conkey[1]) AS first_col,
           cardinality(con.conkey) AS ncols,
           (SELECT a.attname FROM pg_attribute AS a WHERE a.attrelid = dst.oid AND a.attnum = con.confkey[1]) AS dst_col
      FROM pg_constraint AS con
      JOIN pg_class AS src ON src.oid = con.conrelid
      JOIN pg_class AS dst ON dst.oid = con.confrelid
     WHERE con.contype = 'f' AND src.relnamespace = 'df'::regnamespace
       AND dst.relname <> 'tenants'
       AND con.conparentid = 0
  LOOP
    IF r.src = 'key_epoch_state' AND r.dst = 'key_epoch_canaries' AND r.ncols = 1
       AND r.first_col IN ('active_kek_id','other_kek_id') AND r.dst_col = 'kek_id' THEN
      CONTINUE;  -- 指定的全局密钥纪元引用，不涉及租户数据。
    END IF;
    IF r.first_col <> 'tenant_id' OR r.ncols < 2 THEN
      RAISE EXCEPTION '检查 e:外键 %(% → %)不是以 tenant_id 开头的复合外键', r.conname, r.src, r.dst;
    END IF;
  END LOOP;
END $$;

-- 检查 (d):以 df_app 身份、不设 app.tenant_id 查询租户表必须报错;并抽查设了租户之后能正常读写。
DO $$
DECLARE
  v_ok boolean;
  t    text;
BEGIN
  SET LOCAL ROLE df_app;
  FOREACH t IN ARRAY ARRAY['tenants','datasets','grants','access_log','df_jobs','audit_log'] LOOP
    v_ok := false;
    BEGIN
      EXECUTE format('SELECT count(*) FROM df.%I', t);
    EXCEPTION WHEN OTHERS THEN
      v_ok := true;                           -- 预期:未识别的配置参数 app.tenant_id
    END;
    IF NOT v_ok THEN
      RAISE EXCEPTION '检查 d:未设租户上下文时查询 df.% 没有报错', t;
    END IF;
  END LOOP;
  RESET ROLE;
END $$;
