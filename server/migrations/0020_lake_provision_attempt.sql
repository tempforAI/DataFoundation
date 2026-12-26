-- P2-01: owner-only reserved local lake initialization journal.
-- No backfill, native invocation, filesystem operation, status activation,
-- role/credential change, or change to existing customer grants. Ready is
-- NOT active; a future actual deployment verifier must separately activate.
CREATE TABLE df.lake_provision_generations (
  tenant_id uuid PRIMARY KEY REFERENCES df.tenants(id) ON DELETE CASCADE,
  generation uuid NOT NULL UNIQUE CHECK (generation <> '00000000-0000-0000-0000-000000000000'),
  system_identifier bigint NOT NULL CHECK (system_identifier <> 0),
  database_oid oid NOT NULL CHECK (database_oid <> 0),
  role_oid oid NOT NULL CHECK (role_oid <> 0),
  schema_oid oid NOT NULL CHECK (schema_oid <> 0),
  metadata_schema text NOT NULL,
  db_role text NOT NULL,
  data_path text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id,generation),
  CHECK (metadata_schema = 'lake_' || replace(tenant_id::text,'-','')),
  CHECK (db_role = 'df_lake_' || replace(tenant_id::text,'-','')),
  CHECK (data_path = '/data/lake/' || tenant_id::text || '/')
);
SELECT df.enable_tenant_rls('df.lake_provision_generations','');
REVOKE ALL ON df.lake_provision_generations FROM PUBLIC, df_app;

CREATE TABLE df.lake_provision_attempts (
  tenant_id uuid NOT NULL,
  generation uuid NOT NULL,
  attempt_id uuid PRIMARY KEY CHECK (attempt_id <> '00000000-0000-0000-0000-000000000000'),
  attempt_no bigint NOT NULL CHECK (attempt_no >= 1),
  intent text NOT NULL CHECK (intent IN ('initialize','verify_existing')),
  phase text NOT NULL CHECK (phase IN ('claimed','native_started','native_attached','ready','blocked','abandoned')),
  revision bigint NOT NULL CHECK (revision >= 1),
  native_nonce text NOT NULL UNIQUE CHECK (native_nonce ~ '^df-lake-c-[0-9a-f]{32}$'),
  tenant_updated_at timestamptz NOT NULL,
  tenant_policy_version bigint NOT NULL CHECK (tenant_policy_version >= 1),
  catalog_updated_at timestamptz NOT NULL,
  expire_older_than interval NOT NULL CHECK (expire_older_than BETWEEN interval '1 day' AND interval '90 days'),
  delete_older_than interval NOT NULL CHECK (delete_older_than >= interval '1 hour'),
  data_inlining_row_limit integer NOT NULL CHECK (data_inlining_row_limit BETWEEN 0 AND 100000),
  parquet_compression text NOT NULL CHECK (parquet_compression IN ('zstd','snappy')),
  credential_id uuid NOT NULL,
  credential_version integer NOT NULL CHECK (credential_version >= 1),
  credential_updated_at timestamptz NOT NULL,
  credential_kek_id integer NOT NULL CHECK (credential_kek_id >= 1),
  -- Digest of the encrypted envelope only; never plaintext/key material.
  credential_fingerprint bytea NOT NULL CHECK (octet_length(credential_fingerprint)=32),
  key_epoch_generation bigint NOT NULL CHECK (key_epoch_generation >= 1),
  claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  native_started_at timestamptz,
  guard_pid integer CHECK (guard_pid > 0),
  guard_started_at timestamptz,
  native_seen_at timestamptz,
  native_session_count integer CHECK (native_session_count BETWEEN 1 AND 2),
  native_client_addr inet,
  snapshot_id bigint CHECK (snapshot_id >= 0),
  inventory_sha256 bytea CHECK (octet_length(inventory_sha256)=32),
  -- Typed, empty-pristine witness from the future actual native coordinator.
  user_table_count integer CHECK (user_table_count=0),
  lake_file_count integer CHECK (lake_file_count=0),
  inlined_business_rows bigint CHECK (inlined_business_rows=0),
  lake_dev numeric(20,0) CHECK (lake_dev BETWEEN 0 AND 18446744073709551615),
  lake_ino numeric(20,0) CHECK (lake_ino BETWEEN 1 AND 18446744073709551615),
  files_dev numeric(20,0) CHECK (files_dev BETWEEN 0 AND 18446744073709551615),
  files_ino numeric(20,0) CHECK (files_ino BETWEEN 1 AND 18446744073709551615),
  ready_at timestamptz,
  closed_session_count integer CHECK (closed_session_count=0),
  failure_code text CHECK (failure_code IN (
    'native_failed','guard_lost','close_unconfirmed','metadata_changed',
    'partial_catalog','operator_blocked','stale_attempt','abandoned_before_native'
  )),
  UNIQUE (tenant_id,generation,attempt_no),
  FOREIGN KEY (tenant_id,generation) REFERENCES df.lake_provision_generations(tenant_id,generation)
    ON DELETE CASCADE,
  CONSTRAINT lake_attempt_started_shape CHECK (
    num_nonnulls(native_started_at,guard_pid,guard_started_at) IN (0,3)
  ),
  CONSTRAINT lake_attempt_live_shape CHECK (
    num_nonnulls(native_seen_at,native_session_count,native_client_addr,snapshot_id,inventory_sha256,
                 user_table_count,lake_file_count,inlined_business_rows,lake_dev,lake_ino,files_dev,files_ino)
       IN (0,12)
    AND (native_seen_at IS NULL OR native_started_at IS NOT NULL)
  ),
  CONSTRAINT lake_attempt_close_shape CHECK (
    num_nonnulls(ready_at,closed_session_count) IN (0,2)
    AND (ready_at IS NULL OR native_seen_at IS NOT NULL)
  ),
  CONSTRAINT lake_attempt_phase_shape CHECK (
    coalesce(CASE phase
      WHEN 'claimed' THEN native_started_at IS NULL AND failure_code IS NULL
      WHEN 'native_started' THEN native_started_at IS NOT NULL AND native_seen_at IS NULL AND failure_code IS NULL
      WHEN 'native_attached' THEN native_seen_at IS NOT NULL AND ready_at IS NULL AND failure_code IS NULL
      WHEN 'ready' THEN ready_at IS NOT NULL AND failure_code IS NULL
      WHEN 'blocked' THEN failure_code IS NOT NULL AND failure_code <> 'abandoned_before_native'
      WHEN 'abandoned' THEN native_started_at IS NULL AND failure_code = 'abandoned_before_native'
      ELSE false
    END,false)
  )
);
CREATE UNIQUE INDEX lake_attempt_one_unresolved
  ON df.lake_provision_attempts(tenant_id,generation)
  WHERE phase IN ('claimed','native_started','native_attached','ready');
SELECT df.enable_tenant_rls('df.lake_provision_attempts','');
REVOKE ALL ON df.lake_provision_attempts FROM PUBLIC, df_app;

-- Ordinary owner CAS cannot rewind a journal or mutate existing evidence.
-- Keep generation/history even if a catalog is removed while the tenant
-- survives, refusing accidental re-provisioning. Only the preexisting explicit
-- tenant deletion may cascade this journal; no native catalog/files are deleted.
CREATE FUNCTION df.lake_provision_generation_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog,df AS $$
BEGIN
  IF TG_OP='DELETE' AND NOT EXISTS (
      SELECT 1 FROM df.tenants WHERE id=OLD.tenant_id
  ) THEN RETURN OLD; END IF;
  RAISE EXCEPTION 'lake generation immutable' USING ERRCODE='23514';
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_generation_immutable() FROM PUBLIC, df_app;
CREATE TRIGGER lake_provision_generation_immutable
  BEFORE UPDATE OR DELETE ON df.lake_provision_generations
  FOR EACH ROW EXECUTE FUNCTION df.lake_provision_generation_immutable();

CREATE FUNCTION df.lake_provision_attempt_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog,df AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    IF NOT EXISTS(SELECT 1 FROM df.lake_provision_generations
                  WHERE tenant_id=OLD.tenant_id AND generation=OLD.generation) THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'lake attempt immutable' USING ERRCODE='23514';
  END IF;
  IF TG_OP='INSERT' THEN
    IF NEW.phase<>'claimed' OR NEW.revision<>1 THEN
      RAISE EXCEPTION 'lake attempt must start claimed' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.revision<>OLD.revision+1
     OR ROW(NEW.tenant_id,NEW.generation,NEW.attempt_id,NEW.attempt_no,NEW.intent,
            NEW.native_nonce,NEW.tenant_updated_at,NEW.tenant_policy_version,NEW.catalog_updated_at,
            NEW.expire_older_than,NEW.delete_older_than,NEW.data_inlining_row_limit,
            NEW.parquet_compression,NEW.credential_id,NEW.credential_version,
            NEW.credential_updated_at,NEW.credential_kek_id,NEW.credential_fingerprint,
            NEW.key_epoch_generation,NEW.claimed_at)
        IS DISTINCT FROM
        ROW(OLD.tenant_id,OLD.generation,OLD.attempt_id,OLD.attempt_no,OLD.intent,
            OLD.native_nonce,OLD.tenant_updated_at,OLD.tenant_policy_version,OLD.catalog_updated_at,
            OLD.expire_older_than,OLD.delete_older_than,OLD.data_inlining_row_limit,
            OLD.parquet_compression,OLD.credential_id,OLD.credential_version,
            OLD.credential_updated_at,OLD.credential_kek_id,OLD.credential_fingerprint,
            OLD.key_epoch_generation,OLD.claimed_at)
     OR NOT (
       (OLD.phase='claimed' AND NEW.phase IN ('native_started','blocked','abandoned'))
       OR (OLD.phase='native_started' AND NEW.phase IN ('native_attached','blocked'))
       OR (OLD.phase='native_attached' AND NEW.phase IN ('ready','blocked'))
       OR (OLD.phase='ready' AND NEW.phase='blocked')
     ) THEN
    RAISE EXCEPTION 'invalid lake attempt transition' USING ERRCODE='23514';
  END IF;
  IF NEW.phase<>'native_started'
     AND ROW(NEW.native_started_at,NEW.guard_pid,NEW.guard_started_at)
         IS DISTINCT FROM ROW(OLD.native_started_at,OLD.guard_pid,OLD.guard_started_at) THEN
    RAISE EXCEPTION 'lake start witness immutable' USING ERRCODE='23514';
  END IF;
  IF NEW.phase<>'native_attached'
     AND ROW(NEW.native_seen_at,NEW.native_session_count,NEW.native_client_addr,NEW.snapshot_id,
             NEW.inventory_sha256,NEW.user_table_count,NEW.lake_file_count,NEW.inlined_business_rows,
             NEW.lake_dev,NEW.lake_ino,NEW.files_dev,NEW.files_ino)
         IS DISTINCT FROM
         ROW(OLD.native_seen_at,OLD.native_session_count,OLD.native_client_addr,OLD.snapshot_id,
             OLD.inventory_sha256,OLD.user_table_count,OLD.lake_file_count,OLD.inlined_business_rows,
             OLD.lake_dev,OLD.lake_ino,OLD.files_dev,OLD.files_ino) THEN
    RAISE EXCEPTION 'lake live witness immutable' USING ERRCODE='23514';
  END IF;
  IF NEW.phase<>'ready'
     AND ROW(NEW.ready_at,NEW.closed_session_count)
         IS DISTINCT FROM ROW(OLD.ready_at,OLD.closed_session_count) THEN
    RAISE EXCEPTION 'lake close witness immutable' USING ERRCODE='23514';
  END IF;
  NEW.updated_at=clock_timestamp();
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_attempt_transition() FROM PUBLIC,df_app;
CREATE TRIGGER lake_provision_attempt_transition
  BEFORE INSERT OR UPDATE OR DELETE ON df.lake_provision_attempts
  FOR EACH ROW EXECUTE FUNCTION df.lake_provision_attempt_transition();

-- All routines SECURITY INVOKER, explicitly owner-only. No db role or ACL is
-- created/granted by this migration and no general SQL/dynamic user input.
CREATE FUNCTION df.lake_provision_require_owner() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog,df AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_database d
    JOIN pg_catalog.pg_roles r ON r.oid=d.datdba
    JOIN pg_catalog.pg_namespace n ON n.nspname='df' AND n.nspowner=r.oid
    WHERE d.datname=current_database() AND r.rolname=current_user
      AND current_user=session_user AND r.rolcanlogin AND r.rolcreaterole
      AND NOT r.rolsuper AND NOT r.rolcreatedb AND NOT r.rolbypassrls AND NOT r.rolreplication
  ) THEN
    RAISE EXCEPTION 'lake operator unavailable' USING ERRCODE='42501';
  END IF;
  PERFORM pg_catalog.set_config('lock_timeout','2000ms',true);
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_require_owner() FROM PUBLIC,df_app;

CREATE FUNCTION df.lake_provision_schema_empty(p_schema oid) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,df AS $$
  SELECT NOT EXISTS(SELECT 1 FROM pg_catalog.pg_class c WHERE c.relnamespace=p_schema)
    AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_proc p WHERE p.pronamespace=p_schema)
    AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_type t WHERE t.typnamespace=p_schema)
    AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_depend d
      WHERE d.refclassid='pg_catalog.pg_namespace'::pg_catalog.regclass AND d.refobjid=p_schema)
$$;
REVOKE ALL ON FUNCTION df.lake_provision_schema_empty(oid) FROM PUBLIC,df_app;

-- B must eventually call this in its own owner transaction after the role and
-- empty schema are actually created. No current B row is automatically adopted.
CREATE FUNCTION df.lake_provision_record_generation(p_tenant uuid) RETURNS uuid
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  l df.tenant_lake_catalogs%ROWTYPE;
  physical record;
  result uuid;
BEGIN
  PERFORM df.lake_provision_require_owner();
  SELECT c.* INTO l FROM df.tenant_lake_catalogs c
    JOIN df.tenants t ON t.id=c.tenant_id
    WHERE c.tenant_id=p_tenant AND t.status='active' AND t.lake_enabled
      AND c.status='provisioning' AND c.provisioned_at IS NULL
      AND c.storage='local' AND NOT c.encrypted AND c.ducklake_format='1.1'
      AND c.metadata_schema='lake_'||replace(p_tenant::text,'-','')
      AND c.db_role='df_lake_'||replace(p_tenant::text,'-','')
      AND c.data_path='/data/lake/'||p_tenant::text||'/'
    FOR UPDATE OF c,t;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake generation unavailable' USING ERRCODE='23514'; END IF;
  SELECT s.system_identifier,d.oid AS database_oid,r.oid AS role_oid,n.oid AS schema_oid
    INTO physical
    FROM pg_catalog.pg_control_system() s CROSS JOIN pg_catalog.pg_database d
    CROSS JOIN pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_namespace n
    WHERE d.datname=current_database() AND r.rolname=l.db_role AND n.nspname=l.metadata_schema
      AND n.nspowner=r.oid AND r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolcreaterole
      AND NOT r.rolcreatedb AND NOT r.rolbypassrls AND NOT r.rolreplication
      AND NOT r.rolinherit AND r.rolconnlimit=20
      AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
      AND pg_catalog.has_database_privilege(r.oid,d.oid,'CONNECT')
      AND NOT pg_catalog.has_database_privilege(r.oid,d.oid,'CREATE')
      AND NOT pg_catalog.has_database_privilege(r.oid,d.oid,'TEMP')
      AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace x
        WHERE x.oid<>n.oid AND x.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
          AND x.nspname NOT LIKE 'pg_temp_%' AND x.nspname NOT LIKE 'pg_toast_temp_%'
          AND (pg_catalog.has_schema_privilege(r.oid,x.oid,'USAGE')
            OR pg_catalog.has_schema_privilege(r.oid,x.oid,'CREATE')))
      AND df.lake_provision_schema_empty(n.oid);
  IF NOT FOUND THEN RAISE EXCEPTION 'lake generation identity unavailable' USING ERRCODE='23514'; END IF;
  result=pg_catalog.gen_random_uuid();
  INSERT INTO df.lake_provision_generations
    (tenant_id,generation,system_identifier,database_oid,role_oid,schema_oid,metadata_schema,db_role,data_path)
  VALUES (p_tenant,result,physical.system_identifier,physical.database_oid,physical.role_oid,
          physical.schema_oid,l.metadata_schema,l.db_role,l.data_path);
  RETURN result;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_record_generation(uuid) FROM PUBLIC,df_app;

CREATE FUNCTION df.lake_provision_identity_current(g df.lake_provision_generations) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,df AS $$
  SELECT EXISTS (
    SELECT 1 FROM pg_catalog.pg_control_system() s CROSS JOIN pg_catalog.pg_database d
    CROSS JOIN pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_namespace n
    WHERE s.system_identifier=(g).system_identifier AND d.oid=(g).database_oid AND d.datname=current_database()
      AND r.oid=(g).role_oid AND r.rolname=(g).db_role
      AND n.oid=(g).schema_oid AND n.nspname=(g).metadata_schema AND n.nspowner=r.oid
      AND r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolcreaterole AND NOT r.rolcreatedb
      AND NOT r.rolbypassrls AND NOT r.rolreplication AND NOT r.rolinherit AND r.rolconnlimit=20
      AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
      AND pg_catalog.has_database_privilege(r.oid,d.oid,'CONNECT')
      AND NOT pg_catalog.has_database_privilege(r.oid,d.oid,'CREATE')
      AND NOT pg_catalog.has_database_privilege(r.oid,d.oid,'TEMP')
      AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_namespace x
        WHERE x.oid<>n.oid AND x.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
          AND x.nspname NOT LIKE 'pg_temp_%' AND x.nspname NOT LIKE 'pg_toast_temp_%'
          AND (pg_catalog.has_schema_privilege(r.oid,x.oid,'USAGE')
               OR pg_catalog.has_schema_privilege(r.oid,x.oid,'CREATE')))
  )
$$;
REVOKE ALL ON FUNCTION df.lake_provision_identity_current(df.lake_provision_generations) FROM PUBLIC,df_app;

-- Hash solely fixed-width encrypted envelope fields and final ciphertext.
CREATE FUNCTION df.lake_provision_envelope_fingerprint(s df.sealed_secrets) RETURNS bytea
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,df AS $$
  SELECT pg_catalog.sha256((s).wrapped_dek||(s).dek_nonce||(s).nonce||(s).ciphertext)
$$;
REVOKE ALL ON FUNCTION df.lake_provision_envelope_fingerprint(df.sealed_secrets) FROM PUBLIC,df_app;

-- New claims require an actual stable key epoch. Legacy-unverified is
-- intentionally unavailable; this migration neither adopts nor rotates keys.
CREATE FUNCTION df.lake_provision_claim(p_tenant uuid,p_generation uuid,p_intent text)
RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  g df.lake_provision_generations%ROWTYPE;
  l df.tenant_lake_catalogs%ROWTYPE;
  t df.tenants%ROWTYPE;
  s df.sealed_secrets%ROWTYPE;
  e df.key_epoch_state%ROWTYPE;
  a df.lake_provision_attempts%ROWTYPE;
  ever_started boolean;
  next_no bigint;
BEGIN
  PERFORM df.lake_provision_require_owner();
  SELECT * INTO e FROM df.key_epoch_state WHERE singleton FOR SHARE;
  IF NOT FOUND OR e.phase<>'stable' OR e.active_kek_id IS NULL THEN
    RAISE EXCEPTION 'lake key epoch unavailable' USING ERRCODE='23514'; END IF;
  SELECT * INTO g FROM df.lake_provision_generations
    WHERE tenant_id=p_tenant AND generation=p_generation FOR UPDATE;
  IF NOT FOUND OR NOT df.lake_provision_identity_current(g) THEN
    RAISE EXCEPTION 'lake generation changed' USING ERRCODE='23514'; END IF;
  SELECT * INTO t FROM df.tenants WHERE id=p_tenant FOR SHARE;
  IF NOT FOUND OR t.status<>'active' OR NOT t.lake_enabled THEN
    RAISE EXCEPTION 'lake tenant unavailable' USING ERRCODE='23514'; END IF;
  SELECT * INTO l FROM df.tenant_lake_catalogs WHERE tenant_id=p_tenant FOR SHARE;
  IF NOT FOUND OR l.status<>'provisioning' OR l.provisioned_at IS NOT NULL
    OR l.metadata_schema<>g.metadata_schema OR l.db_role<>g.db_role OR l.data_path<>g.data_path
    OR l.storage<>'local' OR l.encrypted OR l.ducklake_format<>'1.1'
    OR extract(year FROM l.expire_older_than)<>0 OR extract(month FROM l.expire_older_than)<>0
    OR extract(year FROM l.delete_older_than)<>0 OR extract(month FROM l.delete_older_than)<>0 THEN
    RAISE EXCEPTION 'lake catalog unavailable' USING ERRCODE='23514'; END IF;
  SELECT * INTO s FROM df.sealed_secrets
    WHERE tenant_id=p_tenant AND owner_id=p_tenant AND owner_kind='lake_catalog_password' FOR SHARE;
  IF NOT FOUND OR s.kek_id<>e.active_kek_id THEN
    RAISE EXCEPTION 'lake credential unavailable' USING ERRCODE='23514'; END IF;
  SELECT coalesce(bool_or(native_started_at IS NOT NULL),false),coalesce(max(attempt_no),0)+1
    INTO ever_started,next_no FROM df.lake_provision_attempts
    WHERE tenant_id=p_tenant AND generation=p_generation;
  IF p_intent IS NULL OR p_intent NOT IN ('initialize','verify_existing')
     OR (p_intent='initialize' AND (ever_started OR NOT df.lake_provision_schema_empty(g.schema_oid)))
     OR (p_intent='verify_existing' AND (NOT ever_started OR df.lake_provision_schema_empty(g.schema_oid)))
     OR EXISTS(SELECT 1 FROM df.lake_provision_attempts
       WHERE tenant_id=p_tenant AND generation=p_generation
         AND phase IN ('claimed','native_started','native_attached','ready')) THEN
    RAISE EXCEPTION 'lake attempt unavailable' USING ERRCODE='23514'; END IF;
  INSERT INTO df.lake_provision_attempts
    (tenant_id,generation,attempt_id,attempt_no,intent,phase,revision,native_nonce,
     tenant_updated_at,tenant_policy_version,catalog_updated_at,expire_older_than,delete_older_than,
     data_inlining_row_limit,parquet_compression,credential_id,credential_version,credential_updated_at,
     credential_kek_id,credential_fingerprint,key_epoch_generation)
  VALUES (p_tenant,p_generation,pg_catalog.gen_random_uuid(),next_no,p_intent,'claimed',1,
          'df-lake-c-'||replace(pg_catalog.gen_random_uuid()::text,'-',''),
          t.updated_at,t.policy_version,l.updated_at,l.expire_older_than,l.delete_older_than,
          l.data_inlining_row_limit,l.parquet_compression,s.id,s.version,s.updated_at,
          s.kek_id,df.lake_provision_envelope_fingerprint(s),e.generation)
  RETURNING * INTO a;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_claim(uuid,uuid,text) FROM PUBLIC,df_app;

-- Lock the actual current rows in each short owner transaction (epoch first).
-- No transaction is held across the native call. Exact envelope/config CAS,
-- not just a caller-provided timestamp or a claimed credential generation.
CREATE FUNCTION df.lake_provision_current(p_attempt uuid,p_revision bigint,p_phase text)
RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  a df.lake_provision_attempts%ROWTYPE;
  g df.lake_provision_generations%ROWTYPE;
  e df.key_epoch_state%ROWTYPE;
  t df.tenants%ROWTYPE;
  l df.tenant_lake_catalogs%ROWTYPE;
  s df.sealed_secrets%ROWTYPE;
BEGIN
  PERFORM df.lake_provision_require_owner();
  SELECT * INTO e FROM df.key_epoch_state WHERE singleton FOR SHARE;
  IF NOT FOUND OR e.phase<>'stable' OR e.active_kek_id IS NULL THEN
    RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  SELECT * INTO a FROM df.lake_provision_attempts WHERE attempt_id=p_attempt
    AND revision=p_revision AND phase=p_phase FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  SELECT * INTO g FROM df.lake_provision_generations WHERE tenant_id=a.tenant_id
    AND generation=a.generation;
  IF NOT FOUND OR NOT df.lake_provision_identity_current(g) THEN
    RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  SELECT * INTO t FROM df.tenants WHERE id=a.tenant_id FOR SHARE;
  IF NOT FOUND OR t.status<>'active' OR NOT t.lake_enabled
    OR t.updated_at<>a.tenant_updated_at OR t.policy_version<>a.tenant_policy_version THEN
    RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  SELECT * INTO l FROM df.tenant_lake_catalogs WHERE tenant_id=a.tenant_id FOR SHARE;
  IF NOT FOUND OR l.status<>'provisioning' OR l.provisioned_at IS NOT NULL
    OR l.metadata_schema<>g.metadata_schema OR l.db_role<>g.db_role OR l.data_path<>g.data_path
    OR l.storage<>'local' OR l.encrypted OR l.ducklake_format<>'1.1'
    OR extract(year FROM l.expire_older_than)<>0 OR extract(month FROM l.expire_older_than)<>0
    OR extract(year FROM l.delete_older_than)<>0 OR extract(month FROM l.delete_older_than)<>0
    OR ROW(l.updated_at,l.expire_older_than,l.delete_older_than,l.data_inlining_row_limit,l.parquet_compression)
       IS DISTINCT FROM ROW(a.catalog_updated_at,a.expire_older_than,a.delete_older_than,
                            a.data_inlining_row_limit,a.parquet_compression) THEN
    RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  SELECT * INTO s FROM df.sealed_secrets WHERE tenant_id=a.tenant_id AND owner_id=a.tenant_id
    AND owner_kind='lake_catalog_password' FOR SHARE;
  IF NOT FOUND OR e.generation<>a.key_epoch_generation OR e.active_kek_id<>a.credential_kek_id
     OR ROW(s.id,s.version,s.updated_at,s.kek_id,df.lake_provision_envelope_fingerprint(s))
        IS DISTINCT FROM ROW(a.credential_id,a.credential_version,a.credential_updated_at,
                             a.credential_kek_id,a.credential_fingerprint) THEN
    RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_current(uuid,bigint,text) FROM PUBLIC,df_app;

-- The exact signed-bigint guard key algorithm used by the prepared lake role.
-- pg_locks splits the 64-bit bit pattern into two unsigned OIDs.
CREATE FUNCTION df.lake_provision_guard_tag(p_tenant uuid)
RETURNS TABLE(class_id oid,object_id oid)
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,df AS $$
  WITH h AS (
    SELECT pg_catalog.sha256(pg_catalog.convert_to('df-lake-init-guard-v1:','UTF8')
      || pg_catalog.uuid_send(p_tenant)) AS v
  )
  SELECT ((get_byte(v,0)::bigint<<24)|(get_byte(v,1)::bigint<<16)
       |(get_byte(v,2)::bigint<<8)|get_byte(v,3)::bigint)::oid,
         ((get_byte(v,4)::bigint<<24)|(get_byte(v,5)::bigint<<16)
       |(get_byte(v,6)::bigint<<8)|get_byte(v,7)::bigint)::oid FROM h
$$;
REVOKE ALL ON FUNCTION df.lake_provision_guard_tag(uuid) FROM PUBLIC,df_app;

CREATE FUNCTION df.lake_provision_guard_valid(
  p_tenant uuid,p_generation uuid,p_pid integer,p_backend_start timestamptz
) RETURNS boolean
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,df AS $$
BEGIN
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  -- Actual independent tenant-role TLS session and held lock, no PID signal.
  RETURN EXISTS(
    SELECT 1 FROM df.lake_provision_generations g
    CROSS JOIN df.lake_provision_guard_tag(g.tenant_id) k
    JOIN pg_catalog.pg_locks l ON l.locktype='advisory' AND l.database=g.database_oid
      AND l.classid=k.class_id AND l.objid=k.object_id AND l.objsubid=1
      AND l.mode='ExclusiveLock' AND l.granted
    JOIN pg_catalog.pg_stat_activity a ON a.pid=l.pid
    JOIN pg_catalog.pg_stat_ssl s ON s.pid=a.pid
    WHERE g.tenant_id=p_tenant AND g.generation=p_generation
      AND a.pid=p_pid AND a.backend_start=p_backend_start
      AND a.datid=g.database_oid AND a.usesysid=g.role_oid AND a.usename=g.db_role
      AND a.backend_type='client backend' AND a.application_name='df-lake-reserved-preflight'
      AND a.client_addr IS NOT NULL AND s.ssl AND s.version IN ('TLSv1.2','TLSv1.3')
  );
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_guard_valid(uuid,uuid,integer,timestamptz) FROM PUBLIC,df_app;

-- Must be committed before invoking native attach/verification. The trusted
-- worker also proves the actual directory empty (initialize) or pristine
-- existing (verify_existing) and uses this already-durable application nonce.
CREATE FUNCTION df.lake_provision_mark_started(
  p_attempt uuid,p_revision bigint,p_guard_pid integer,p_guard_start timestamptz
) RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  a df.lake_provision_attempts%ROWTYPE;
  g df.lake_provision_generations%ROWTYPE;
BEGIN
  a=df.lake_provision_current(p_attempt,p_revision,'claimed');
  SELECT * INTO g FROM df.lake_provision_generations WHERE tenant_id=a.tenant_id AND generation=a.generation;
  IF p_guard_pid IS NULL OR p_guard_pid<=0 OR p_guard_start IS NULL
    OR NOT df.lake_provision_guard_valid(a.tenant_id,a.generation,p_guard_pid,p_guard_start)
    OR (a.intent='initialize' AND NOT df.lake_provision_schema_empty(g.schema_oid))
    OR (a.intent='verify_existing' AND df.lake_provision_schema_empty(g.schema_oid)) THEN
    RAISE EXCEPTION 'lake initialization guard unavailable' USING ERRCODE='23514'; END IF;
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  IF EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity WHERE application_name=a.native_nonce) THEN
    RAISE EXCEPTION 'lake native nonce already observed' USING ERRCODE='23514'; END IF;
  UPDATE df.lake_provision_attempts SET phase='native_started',revision=revision+1,
    native_started_at=clock_timestamp(),guard_pid=p_guard_pid,guard_started_at=p_guard_start
  WHERE attempt_id=p_attempt AND revision=p_revision AND phase='claimed'
  RETURNING * INTO a;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_mark_started(uuid,bigint,integer,timestamptz) FROM PUBLIC,df_app;

-- Independently re-read only the actually verified DuckLake 1.1 catalog
-- metadata keys and relation ownership. Unknown extension tables/snapshot
-- layout are not guessed in this migration. The native coordinator must also
-- measure the pristine user-table/file/inline inventory and initial snapshot.
CREATE FUNCTION df.lake_provision_native_metadata_current(a df.lake_provision_attempts)
RETURNS boolean LANGUAGE plpgsql STABLE SET search_path=pg_catalog,df AS $$
DECLARE
  g df.lake_provision_generations%ROWTYPE;
  keys record;
  facts jsonb;
  expire_value interval;
  delete_value interval;
BEGIN
  SELECT * INTO g FROM df.lake_provision_generations WHERE tenant_id=a.tenant_id AND generation=a.generation;
  IF NOT FOUND OR NOT df.lake_provision_identity_current(g)
    OR NOT EXISTS(SELECT 1 FROM pg_catalog.pg_class c WHERE c.relnamespace=g.schema_oid
      AND c.relname='ducklake_metadata' AND c.relkind='r' AND c.relowner=g.role_oid) THEN
    RETURN false;
  END IF;
  EXECUTE pg_catalog.format(
    'SELECT count(*) AS n,count(DISTINCT key) AS distinct_n,jsonb_object_agg(key,value) AS facts
       FROM %I.ducklake_metadata
       WHERE key IN (''version'',''encrypted'',''data_path'',''expire_older_than'',''delete_older_than'',''parquet_compression'')',
    g.metadata_schema
  ) INTO keys;
  IF keys.n<>6 OR keys.distinct_n<>6 OR keys.facts IS NULL THEN RETURN false; END IF;
  facts=keys.facts;
  IF facts->>'version' IS DISTINCT FROM '1.1'
    OR facts->>'encrypted' IS DISTINCT FROM 'false'
    OR facts->>'data_path' IS DISTINCT FROM g.data_path
    OR facts->>'parquet_compression' IS DISTINCT FROM a.parquet_compression THEN RETURN false; END IF;
  expire_value=(facts->>'expire_older_than')::interval;
  delete_value=(facts->>'delete_older_than')::interval;
  RETURN coalesce(expire_value=a.expire_older_than AND delete_value=a.delete_older_than
    AND extract(year FROM expire_value)=0 AND extract(month FROM expire_value)=0
    AND extract(year FROM delete_value)=0 AND extract(month FROM delete_value)=0,false);
EXCEPTION WHEN OTHERS THEN
  -- Never echo metadata contents, path or native catalog errors.
  RETURN false;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_native_metadata_current(df.lake_provision_attempts) FROM PUBLIC,df_app;

-- Write the durable live witness while the native scanner is actually
-- connected, never after close. Counts/address come from real PG sessions,
-- not externally supplied booleans. The remaining pristine native inventory
-- and path inode values are internal trusted coordinator observations; the
-- future deployment verifier must independently implement them before use.
CREATE FUNCTION df.lake_provision_mark_attached(
  p_attempt uuid,p_revision bigint,p_snapshot_id bigint,p_inventory_sha256 bytea,
  p_user_tables integer,p_lake_files integer,p_inlined_rows bigint,
  p_lake_dev numeric,p_lake_ino numeric,p_files_dev numeric,p_files_ino numeric
) RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  a df.lake_provision_attempts%ROWTYPE;
  g df.lake_provision_generations%ROWTYPE;
  sessions record;
BEGIN
  a=df.lake_provision_current(p_attempt,p_revision,'native_started');
  SELECT * INTO g FROM df.lake_provision_generations WHERE tenant_id=a.tenant_id AND generation=a.generation;
  IF NOT df.lake_provision_guard_valid(a.tenant_id,a.generation,a.guard_pid,a.guard_started_at)
    OR NOT df.lake_provision_native_metadata_current(a)
    OR p_snapshot_id IS NULL OR p_snapshot_id<0
    OR p_inventory_sha256 IS NULL OR octet_length(p_inventory_sha256)<>32
    OR p_user_tables IS DISTINCT FROM 0 OR p_lake_files IS DISTINCT FROM 0
    OR p_inlined_rows IS DISTINCT FROM 0::bigint
    OR p_lake_dev IS NULL OR p_lake_ino IS NULL OR p_files_dev IS NULL OR p_files_ino IS NULL
    OR p_lake_dev<>trunc(p_lake_dev) OR p_lake_ino<>trunc(p_lake_ino)
    OR p_files_dev<>trunc(p_files_dev) OR p_files_ino<>trunc(p_files_ino)
    OR p_lake_dev NOT BETWEEN 0 AND 18446744073709551615
    OR p_lake_ino NOT BETWEEN 1 AND 18446744073709551615
    OR p_files_dev NOT BETWEEN 0 AND 18446744073709551615
    OR p_files_ino NOT BETWEEN 1 AND 18446744073709551615 THEN
    RAISE EXCEPTION 'lake native witness unavailable' USING ERRCODE='23514'; END IF;
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  SELECT count(*) AS n,count(DISTINCT x.client_addr) AS addresses,
         min(pg_catalog.host(x.client_addr))::inet AS client_addr,
         coalesce(bool_and(coalesce(x.datid=g.database_oid AND x.usesysid=g.role_oid
           AND x.usename=g.db_role AND x.backend_type='client backend'
           AND x.client_addr IS NOT NULL AND s.ssl AND s.version IN ('TLSv1.2','TLSv1.3'),false)),false) AS valid
    INTO sessions
    FROM pg_catalog.pg_stat_activity x LEFT JOIN pg_catalog.pg_stat_ssl s ON s.pid=x.pid
    WHERE x.application_name=a.native_nonce;
  IF sessions.n NOT BETWEEN 1 AND 2 OR sessions.addresses<>1 OR sessions.client_addr IS NULL
     OR sessions.valid IS NOT TRUE THEN
    RAISE EXCEPTION 'lake native sessions unavailable' USING ERRCODE='23514'; END IF;
  UPDATE df.lake_provision_attempts SET phase='native_attached',revision=revision+1,
    native_seen_at=clock_timestamp(),native_session_count=sessions.n::integer,
    native_client_addr=sessions.client_addr,snapshot_id=p_snapshot_id,inventory_sha256=p_inventory_sha256,
    user_table_count=p_user_tables,lake_file_count=p_lake_files,inlined_business_rows=p_inlined_rows,
    lake_dev=p_lake_dev,lake_ino=p_lake_ino,files_dev=p_files_dev,files_ino=p_files_ino
  WHERE attempt_id=p_attempt AND revision=p_revision AND phase='native_started'
  RETURNING * INTO a;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_mark_attached(uuid,bigint,bigint,bytea,integer,integer,bigint,numeric,numeric,numeric,numeric)
  FROM PUBLIC,df_app;

-- After actual native handle close and same nonce zero, while the actual
-- initializer session lock remains held, durably mark only READY.
-- A future activation must acquire the same tenant transaction-level advisory
-- lock after guard close and reprove current physical/deployment conditions.
CREATE FUNCTION df.lake_provision_mark_ready(p_attempt uuid,p_revision bigint)
RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE a df.lake_provision_attempts%ROWTYPE;
BEGIN
  a=df.lake_provision_current(p_attempt,p_revision,'native_attached');
  IF NOT df.lake_provision_guard_valid(a.tenant_id,a.generation,a.guard_pid,a.guard_started_at)
     OR NOT df.lake_provision_native_metadata_current(a) THEN
    RAISE EXCEPTION 'lake native close witness unavailable' USING ERRCODE='23514'; END IF;
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  IF EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity WHERE application_name=a.native_nonce) THEN
    RAISE EXCEPTION 'lake native sessions remain' USING ERRCODE='23514'; END IF;
  UPDATE df.lake_provision_attempts SET phase='ready',revision=revision+1,
    ready_at=clock_timestamp(),closed_session_count=0
  WHERE attempt_id=p_attempt AND revision=p_revision AND phase='native_attached'
  RETURNING * INTO a;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_mark_ready(uuid,bigint) FROM PUBLIC,df_app;

-- Mark an uncertain/failed attempt blocked, preserving its earlier evidence.
-- Blocking does not release a native session/guard or authorize another
-- initialize. Only a future explicit verify_existing recovery may follow.
CREATE FUNCTION df.lake_provision_block(p_attempt uuid,p_revision bigint,p_code text)
RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE a df.lake_provision_attempts%ROWTYPE;
BEGIN
  PERFORM df.lake_provision_require_owner();
  IF p_code IS NULL OR p_code NOT IN ('native_failed','guard_lost','close_unconfirmed',
       'metadata_changed','partial_catalog','operator_blocked','stale_attempt') THEN
    RAISE EXCEPTION 'lake failure code unavailable' USING ERRCODE='23514'; END IF;
  UPDATE df.lake_provision_attempts SET phase='blocked',revision=revision+1,failure_code=p_code
  WHERE attempt_id=p_attempt AND revision=p_revision
    AND phase IN ('claimed','native_started','native_attached','ready') RETURNING * INTO a;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_block(uuid,bigint,text) FROM PUBLIC,df_app;

-- Abandon only before native started. A present advisory holder or any
-- observed nonce session makes this CAS unavailable, not a cancellation of
-- someone else's actual process. External process/directory proof still required.
CREATE FUNCTION df.lake_provision_abandon_claim(p_attempt uuid,p_revision bigint)
RETURNS df.lake_provision_attempts
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  a df.lake_provision_attempts%ROWTYPE;
  g df.lake_provision_generations%ROWTYPE;
BEGIN
  a=df.lake_provision_current(p_attempt,p_revision,'claimed');
  SELECT * INTO g FROM df.lake_provision_generations WHERE tenant_id=a.tenant_id AND generation=a.generation;
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  IF EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity WHERE application_name=a.native_nonce)
     OR EXISTS(
       SELECT 1 FROM df.lake_provision_guard_tag(a.tenant_id) k
       JOIN pg_catalog.pg_locks l ON l.locktype='advisory' AND l.database=g.database_oid
         AND l.classid=k.class_id AND l.objid=k.object_id AND l.objsubid=1 AND l.granted
     )
     OR (a.intent='initialize' AND NOT df.lake_provision_schema_empty(g.schema_oid)) THEN
    RAISE EXCEPTION 'lake abandonment unavailable' USING ERRCODE='23514'; END IF;
  UPDATE df.lake_provision_attempts SET phase='abandoned',revision=revision+1,
    failure_code='abandoned_before_native'
  WHERE attempt_id=p_attempt AND revision=p_revision AND phase='claimed' RETURNING * INTO a;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake attempt changed' USING ERRCODE='23514'; END IF;
  RETURN a;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_abandon_claim(uuid,bigint) FROM PUBLIC,df_app;

-- Fence ordinary owner DML as well as the reserved CAS functions. This
-- independently rechecks the actual PG evidence, so a direct phase UPDATE
-- cannot accidentally skip native/close evidence. A compromised database
-- owner can disable DDL triggers; that operator is outside this trust boundary.
CREATE FUNCTION df.lake_provision_attempt_evidence_fence() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,df AS $$
DECLARE
  g df.lake_provision_generations%ROWTYPE;
  live record;
  prior_started boolean;
BEGIN
  SELECT * INTO g FROM df.lake_provision_generations
    WHERE tenant_id=NEW.tenant_id AND generation=NEW.generation;
  IF NOT FOUND THEN RAISE EXCEPTION 'lake generation unavailable' USING ERRCODE='23514'; END IF;
  IF TG_OP='INSERT' THEN
    -- The generation-row lock serializes even direct owner attempt INSERT.
    PERFORM 1 FROM df.lake_provision_generations
      WHERE tenant_id=NEW.tenant_id AND generation=NEW.generation FOR UPDATE;
    SELECT EXISTS(SELECT 1 FROM df.lake_provision_attempts a
      WHERE a.tenant_id=NEW.tenant_id AND a.generation=NEW.generation
        AND a.native_started_at IS NOT NULL) INTO prior_started;
    IF (NEW.intent='initialize' AND (prior_started OR NOT df.lake_provision_schema_empty(g.schema_oid)))
       OR (NEW.intent='verify_existing' AND (NOT prior_started OR df.lake_provision_schema_empty(g.schema_oid))) THEN
      RAISE EXCEPTION 'lake initialization history unavailable' USING ERRCODE='23514'; END IF;
    RETURN NEW;
  END IF;
  IF NEW.phase NOT IN ('native_started','native_attached','ready','abandoned') THEN RETURN NEW; END IF;
  IF NEW.phase='abandoned' THEN
    IF EXISTS(SELECT 1 FROM df.lake_provision_guard_tag(NEW.tenant_id) k
      JOIN pg_catalog.pg_locks l ON l.locktype='advisory' AND l.database=g.database_oid
        AND l.classid=k.class_id AND l.objid=k.object_id AND l.objsubid=1 AND l.granted) THEN
      RAISE EXCEPTION 'lake abandonment unavailable' USING ERRCODE='23514'; END IF;
  ELSIF NOT df.lake_provision_guard_valid(NEW.tenant_id,NEW.generation,NEW.guard_pid,NEW.guard_started_at) THEN
    RAISE EXCEPTION 'lake initialization guard unavailable' USING ERRCODE='23514';
  END IF;
  IF NEW.phase='native_started' AND NEW.intent='initialize'
     AND NOT df.lake_provision_schema_empty(g.schema_oid) THEN
    RAISE EXCEPTION 'lake initialization not empty' USING ERRCODE='23514'; END IF;
  IF NEW.phase IN ('native_attached','ready') AND NOT df.lake_provision_native_metadata_current(NEW) THEN
    RAISE EXCEPTION 'lake native metadata unavailable' USING ERRCODE='23514'; END IF;
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  SELECT count(*) AS n,count(DISTINCT x.client_addr) AS addresses,
         min(pg_catalog.host(x.client_addr))::inet AS client_addr,
         coalesce(bool_and(coalesce(x.datid=g.database_oid AND x.usesysid=g.role_oid
           AND x.usename=g.db_role AND x.backend_type='client backend'
           AND x.client_addr IS NOT NULL AND s.ssl AND s.version IN ('TLSv1.2','TLSv1.3'),false)),false) AS valid
    INTO live
    FROM pg_catalog.pg_stat_activity x LEFT JOIN pg_catalog.pg_stat_ssl s ON s.pid=x.pid
    WHERE x.application_name=NEW.native_nonce;
  IF NEW.phase='native_attached' THEN
    IF live.n NOT BETWEEN 1 AND 2 OR live.addresses<>1 OR live.valid IS NOT TRUE
      OR live.n IS DISTINCT FROM NEW.native_session_count::bigint
      OR live.client_addr IS DISTINCT FROM NEW.native_client_addr THEN
      RAISE EXCEPTION 'lake native live witness unavailable' USING ERRCODE='23514'; END IF;
  ELSIF live.n<>0 THEN
    RAISE EXCEPTION 'lake native sessions remain' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_attempt_evidence_fence() FROM PUBLIC,df_app;
CREATE TRIGGER lake_provision_attempt_evidence_fence
  BEFORE INSERT OR UPDATE ON df.lake_provision_attempts
  FOR EACH ROW EXECUTE FUNCTION df.lake_provision_attempt_evidence_fence();

-- Existing customer's catalog rows/grants are untouched. For an explicitly
-- recorded NEW reserved generation, no caller (including owner) may set
-- active/provisioned directly in this migration. The fixed-search-path
-- definer trigger can see the owner-only generation without granting app
-- journal visibility. It returns no protected row or native witness.
CREATE FUNCTION df.lake_provision_status_fence() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,df AS $$
BEGIN
  IF EXISTS(SELECT 1 FROM df.lake_provision_generations g WHERE g.tenant_id=NEW.tenant_id)
     AND (NEW.status='active' OR NEW.provisioned_at IS NOT NULL) THEN
    RAISE EXCEPTION 'lake activation unavailable' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.lake_provision_status_fence() FROM PUBLIC,df_app;
CREATE TRIGGER lake_provision_status_fence
  BEFORE INSERT OR UPDATE OF tenant_id, status, provisioned_at ON df.tenant_lake_catalogs
  FOR EACH ROW EXECUTE FUNCTION df.lake_provision_status_fence();

-- No production activation or CLI/service registration in this migration.
-- Existing customer rows/privileges are deliberately unchanged. The fence
-- applies only to explicitly registered reserved generations. Future runtime
-- must require a separate owner-only activated witness; a legacy catalog
-- active label, or this journal's ready alone, is never proof.
