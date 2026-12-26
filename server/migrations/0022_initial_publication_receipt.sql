-- Immutable receipt of the reserved first metadata publication transaction.
-- No backfill, activation, recovery, native operation, authorization or
-- historical data adoption. The original 0021 journal remains unchanged.
-- A receipt is historical evidence of this transaction, not proof that a
-- later reader is authorized or that the original native snapshot is current.
CREATE TABLE df.sync_initial_publication_receipts (
  tenant_id uuid NOT NULL,
  attempt_id uuid NOT NULL,
  version smallint NOT NULL DEFAULT 1 CHECK (version=1),
  audit_id uuid NOT NULL,
  native_schema_id bigint NOT NULL CHECK (native_schema_id>0),
  native_table_id bigint NOT NULL CHECK (native_table_id>0),
  native_table_uuid uuid NOT NULL CHECK (native_table_uuid<>'00000000-0000-0000-0000-000000000000'),
  snapshot_id bigint NOT NULL CHECK (snapshot_id>0),
  snapshot_time timestamptz NOT NULL CHECK (isfinite(snapshot_time)),
  row_count integer NOT NULL CHECK (row_count BETWEEN 0 AND 10000),
  file_count bigint NOT NULL CHECK (file_count>=0),
  file_bytes bigint NOT NULL CHECK (file_bytes>=0),
  publication_digest text NOT NULL CHECK (publication_digest ~ '^[0-9a-f]{64}$'),
  -- Values below are populated by the invoker trigger from the actual
  -- terminal metadata, never from caller JSON. No row values or credentials.
  column_shape jsonb NOT NULL CHECK (
    jsonb_typeof(column_shape)='array' AND jsonb_array_length(column_shape) BETWEEN 3 AND 130
    AND octet_length(column_shape::text)<=65536),
  policy_version bigint NOT NULL CHECK (policy_version>=0),
  org_authz_version bigint NOT NULL CHECK (org_authz_version>=0),
  lake_table_count integer NOT NULL CHECK (lake_table_count=1),
  lake_bytes_used bigint NOT NULL CHECK (lake_bytes_used=file_bytes),
  published_at timestamptz NOT NULL CHECK (isfinite(published_at)),
  result jsonb NOT NULL CHECK (jsonb_typeof(result)='object' AND octet_length(result::text)<=4096),
  PRIMARY KEY (tenant_id,attempt_id),
  UNIQUE (tenant_id,audit_id),
  CONSTRAINT sync_initial_receipt_attempt_fk FOREIGN KEY (tenant_id,attempt_id)
    REFERENCES df.sync_initial_attempts(tenant_id,id)
);
SELECT df.enable_tenant_rls('df.sync_initial_publication_receipts', 'SELECT, INSERT');

-- A transaction-local integrity check, not a privilege boundary against a
-- compromised df_app. In particular the native facts/file_count and digest
-- originate in the reserved trusted Python READ_ONLY verifier, not this SQL.
-- xmin checks deliberately require the actual terminal row versions from this
-- top-level metadata transaction, not an after-the-fact matching receipt.
CREATE FUNCTION df.check_initial_publication_receipt() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,df AS $$
DECLARE
  a df.sync_initial_attempts%ROWTYPE;
  r df.sync_runs%ROWTYPE;
  j df.df_jobs%ROWTYPE;
  c df.dataset_columns%ROWTYPE;
  src df.dataset_columns%ROWTYPE;
  result_doc jsonb;
  shape_doc jsonb := '[]'::jsonb;
  business integer := 0;
  ordinal_expected integer := 0;
  -- xid8 contains the epoch; xmin is the physical 32-bit transaction id.
  current_xmin xid := ((pg_current_xact_id()::text::numeric % 4294967296)::text)::xid;
BEGIN
  -- RLS remains active in this SECURITY INVOKER function.
  SELECT * INTO STRICT a FROM df.sync_initial_attempts
   WHERE tenant_id=NEW.tenant_id AND id=NEW.attempt_id;
  IF NEW.version<>1 OR NEW.row_count<>a.input_rows THEN
    RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
  END IF;

  result_doc := jsonb_build_object(
    'initial_attempt_id',a.id::text,'target_dataset_id',a.target_dataset_id::text,
    'run_id',a.run_id::text,'snapshot_id',NEW.snapshot_id,'rows',NEW.row_count,
    'bytes_written',NEW.file_bytes,'publication_digest',NEW.publication_digest);

  SELECT * INTO STRICT r FROM df.sync_runs x
   WHERE x.tenant_id=a.tenant_id AND x.id=a.run_id AND x.sync_id=a.sync_id
     AND x.job_id=a.job_id AND x.xmin=current_xmin AND x.mode='full' AND x.status='succeeded'
     AND x.rows_read=a.input_rows AND x.rows_inserted=a.input_rows
     AND x.rows_updated=0 AND x.rows_soft_deleted=0 AND x.cast_failures=0
     AND x.cursor_before IS NULL AND x.cursor_after IS NULL
     AND x.snapshot_ids=ARRAY[NEW.snapshot_id] AND x.bytes_written=NEW.file_bytes
     AND x.chunks_done=1 AND x.warnings='[]'::jsonb AND x.error_code='' AND x.error_message=''
     AND x.started_at<=NEW.snapshot_time AND NEW.snapshot_time<=x.finished_at
     AND x.duration_ms=floor(extract(epoch FROM (x.finished_at-x.started_at))*1000)::integer;

  IF NOT EXISTS (
    SELECT 1 FROM df.syncs s WHERE s.tenant_id=a.tenant_id AND s.id=a.sync_id
      AND s.xmin=current_xmin AND s.mode='full' AND s.enabled AND s.state='active'
      AND s.source_dataset_id=a.source_dataset_id AND s.owner_id=a.owner_id
      AND s.target_name=a.target_name AND s.target_dataset_id=a.target_dataset_id
      AND s.last_run_id=a.run_id AND s.last_success_at=r.finished_at
      AND s.updated_at=r.finished_at AND s.cursor_value IS NULL
  ) OR NOT EXISTS (
    SELECT 1 FROM df.datasets d WHERE d.tenant_id=a.tenant_id AND d.id=a.target_dataset_id
      AND d.xmin=current_xmin AND d.space='raw' AND d.name=a.target_name
      AND d.kind='lake' AND d.storage='ducklake' AND d.origin='sync'
      AND d.source_id IS NULL AND d.view_sql IS NULL
      AND d.owner_id=a.owner_id AND d.created_by=a.owner_id
      AND d.row_estimate=a.input_rows AND d.last_loaded_at=NEW.snapshot_time
      AND d.last_snapshot_id=NEW.snapshot_id AND d.quality_status='unknown'
      AND cardinality(d.primary_key)=0 AND cardinality(d.required_filters)=0
      AND d.schema_drift IS NULL AND NOT d.upstream_deleted
      AND d.physical=jsonb_build_object('native_identity',jsonb_build_object(
        'schema_id',NEW.native_schema_id,'table_id',NEW.native_table_id,
        'table_uuid',NEW.native_table_uuid::text))
  ) OR NOT EXISTS (
    SELECT 1 FROM df.datasets d JOIN df.sources s
      ON s.tenant_id=d.tenant_id AND s.id=d.source_id
    WHERE d.tenant_id=a.tenant_id AND d.id=a.source_dataset_id
      AND d.kind='federated' AND d.updated_at=a.dataset_updated_at
      AND s.config_version=a.source_config_version
  ) OR NOT EXISTS (
    SELECT 1 FROM df.org_members o WHERE o.tenant_id=a.tenant_id AND o.id=a.owner_id
      AND o.identity='owner' AND o.status='active'
  ) OR EXISTS (
    SELECT 1 FROM df.grants g WHERE g.tenant_id=a.tenant_id
      AND (g.resource_type='all' OR (g.resource_type='space' AND g.resource_ref='raw')
        OR (g.resource_type='dataset' AND g.resource_ref=a.target_dataset_id::text))
  ) OR (
    SELECT count(*) FROM df.datasets d WHERE d.tenant_id=a.tenant_id AND d.kind='lake'
  )<>1 OR NOT EXISTS (
    SELECT 1 FROM df.tenants t WHERE t.id=a.tenant_id AND t.xmin=current_xmin
      AND t.status='active' AND t.lake_enabled AND t.lake_quota_bytes IS NULL
      AND t.lake_table_limit>=1 AND t.lake_table_count=1 AND t.lake_bytes_used=NEW.file_bytes
      AND t.policy_version=a.policy_version+1 AND t.org_authz_version=a.org_authz_version
      AND t.usage_updated_at=r.finished_at AND t.updated_at=r.finished_at
  ) THEN
    RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
  END IF;

  SELECT * INTO STRICT j FROM df.df_jobs x
   WHERE x.tenant_id=a.tenant_id AND x.id=a.job_id AND x.xmin=current_xmin
     AND x.kind='sync_run' AND x.target_id=a.sync_id
     AND x.payload=jsonb_build_object('run_id',a.run_id::text)
     AND x.status='done' AND x.attempts=a.job_attempt AND x.locked_by<>''
     AND x.locked_until IS NULL AND x.finished_at>=r.finished_at AND x.last_error=''
     AND x.result=result_doc;

  IF NOT EXISTS (
    SELECT 1 FROM df.audit_log l WHERE l.tenant_id=a.tenant_id AND l.id=NEW.audit_id
      AND l.xmin=current_xmin AND l.actor_kind='system' AND l.actor_id='' AND l.actor_name=''
      AND l.action='sync.initial_publish' AND l.target_type='dataset'
      AND l.target_id=a.target_dataset_id::text AND l.target_name='raw.'||a.target_name
      AND l.outcome='ok' AND l.detail=result_doc AND l.before IS NULL AND l.after IS NULL
      AND l.occurred_at>=r.finished_at AND l.occurred_at<=j.finished_at
  ) OR (
    SELECT count(*) FROM df.audit_log l WHERE l.tenant_id=a.tenant_id
      AND l.action='sync.initial_publish' AND l.target_id=a.target_dataset_id::text
  )<>1 OR NOT EXISTS (
    SELECT 1 FROM df.lineage_edges e WHERE e.tenant_id=a.tenant_id AND e.xmin=current_xmin
      AND e.from_type='dataset' AND e.from_id=a.source_dataset_id::text
      AND e.to_type='dataset' AND e.to_id=a.target_dataset_id::text
      AND e.via_type='sync' AND e.via_id=a.sync_id::text
  ) OR (
    SELECT count(*) FROM df.lineage_edges e WHERE e.tenant_id=a.tenant_id
      AND e.via_type='sync' AND e.via_id=a.sync_id::text
  )<>1 THEN
    RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
  END IF;

  -- Exact target column versions including two trailing system columns.
  -- Construct the same ordered non-secret column summary as publication;
  -- source UUIDs are independently joined, not accepted from client JSON.
  FOR c IN SELECT * FROM df.dataset_columns x
    WHERE x.tenant_id=a.tenant_id AND x.dataset_id=a.target_dataset_id
      AND x.xmin=current_xmin ORDER BY x.ordinal LIMIT 131
  LOOP
    ordinal_expected := ordinal_expected+1;
    IF ordinal_expected>130 OR c.ordinal<>ordinal_expected OR NOT c.nullable
       OR c.mask_fn IS NOT NULL OR c.sensitivity_pending OR c.sensitivity_auto_raised
       OR c.suspected_credential OR c.deprecated OR c.removed_at IS NOT NULL THEN
      RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
    END IF;
    IF NOT c.is_system THEN
      IF ordinal_expected<>business+1 OR business>=128 OR c.sensitivity NOT IN ('public','internal')
         OR c.name !~ '^[a-z][a-z0-9_]{0,62}$' OR c.name ~ '^df_'
         OR c.semantic_type IN ('person','phone','email','id_card','bank','name','place','file') THEN
        RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
      END IF;
      SELECT * INTO STRICT src FROM df.dataset_columns s
       WHERE s.tenant_id=a.tenant_id AND s.dataset_id=a.source_dataset_id AND s.name=c.source_column
         AND s.logical_type=c.logical_type AND s.engine_type=c.engine_type
         AND s.semantic_type IS NOT DISTINCT FROM c.semantic_type AND s.sensitivity=c.sensitivity
         AND NOT s.is_system AND s.mask_fn IS NULL AND NOT s.sensitivity_pending
         AND NOT s.sensitivity_auto_raised AND NOT s.suspected_credential
         AND NOT s.deprecated AND s.removed_at IS NULL;
      IF NOT EXISTS (
        SELECT 1 FROM df.lineage_columns e WHERE e.tenant_id=a.tenant_id AND e.xmin=current_xmin
          AND e.to_dataset_id=a.target_dataset_id AND e.to_column=c.name
          AND e.from_dataset_id=a.source_dataset_id AND e.from_column=src.name
          AND e.kind='direct' AND e.via_type='sync' AND e.via_id=a.sync_id::text
      ) THEN
        RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
      END IF;
      business := business+1;
      shape_doc := shape_doc || jsonb_build_array(jsonb_build_array(
        c.name,c.logical_type,c.engine_type,c.sensitivity,c.semantic_type,false,src.id::text,src.name));
    ELSE
      IF c.sensitivity<>'secret' OR c.source_column<>'' OR c.semantic_type IS NOT NULL OR NOT (
        (ordinal_expected=business+1 AND c.name='_df_loaded_at'
          AND c.logical_type='timestamptz' AND c.engine_type='TIMESTAMPTZ')
        OR (ordinal_expected=business+2 AND c.name='_df_run_id'
          AND c.logical_type='uuid' AND c.engine_type='UUID')
      ) THEN
        RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
      END IF;
      shape_doc := shape_doc || jsonb_build_array(jsonb_build_array(
        c.name,c.logical_type,c.engine_type,c.sensitivity,c.semantic_type,true,NULL::text,NULL::text));
    END IF;
  END LOOP;
  IF business<1 OR ordinal_expected<>business+2 OR (
    SELECT count(*) FROM df.dataset_columns x
     WHERE x.tenant_id=a.tenant_id AND x.dataset_id=a.target_dataset_id
  )<>ordinal_expected OR (
    SELECT count(*) FROM df.lineage_columns e
     WHERE e.tenant_id=a.tenant_id AND e.via_type='sync' AND e.via_id=a.sync_id::text
  )<>business THEN
    RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
  END IF;

  NEW.column_shape := shape_doc;
  NEW.policy_version := a.policy_version+1;
  NEW.org_authz_version := a.org_authz_version;
  NEW.lake_table_count := 1;
  NEW.lake_bytes_used := NEW.file_bytes;
  NEW.published_at := r.finished_at;
  NEW.result := result_doc;
  RETURN NEW;
EXCEPTION WHEN NO_DATA_FOUND OR TOO_MANY_ROWS THEN
  RAISE EXCEPTION 'initial publication receipt mismatch' USING ERRCODE='23514';
END $$;
REVOKE ALL ON FUNCTION df.check_initial_publication_receipt() FROM PUBLIC;
CREATE TRIGGER initial_publication_receipt_check BEFORE INSERT
  ON df.sync_initial_publication_receipts FOR EACH ROW
  EXECUTE FUNCTION df.check_initial_publication_receipt();
