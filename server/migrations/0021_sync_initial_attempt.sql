-- Durable first-run native start intent. No historical backfill, native
-- attachment, data publication or automatic recovery. A started attempt is
-- permanently recorded until an explicitly verified forward recovery path.
ALTER TABLE df.sync_runs
  ADD CONSTRAINT sync_runs_bound_sync_key UNIQUE (tenant_id,id,sync_id);

CREATE TABLE df.sync_initial_attempts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  sync_id uuid NOT NULL,
  run_id uuid NOT NULL,
  job_id uuid NOT NULL,
  job_attempt integer NOT NULL CHECK (job_attempt>0),
  owner_id uuid NOT NULL,
  source_dataset_id uuid NOT NULL,
  target_dataset_id uuid NOT NULL,
  target_name text NOT NULL CHECK (target_name ~ '^[a-z][a-z0-9_]{0,62}$' AND target_name !~ '^df_'),
  sync_updated_at timestamptz NOT NULL,
  dataset_updated_at timestamptz NOT NULL,
  definition_sha256 text NOT NULL CHECK (definition_sha256 ~ '^[0-9a-f]{64}$'),
  source_generation_sha256 text NOT NULL CHECK (source_generation_sha256 ~ '^[0-9a-f]{64}$'),
  source_config_version bigint NOT NULL CHECK (source_config_version>0),
  policy_version bigint NOT NULL CHECK (policy_version>=0),
  org_authz_version bigint NOT NULL CHECK (org_authz_version>=0),
  epoch_generation bigint NOT NULL CHECK (epoch_generation>=0),
  epoch_active integer NOT NULL CHECK (epoch_active>0),
  input_rows integer NOT NULL CHECK (input_rows BETWEEN 0 AND 10000),
  retained_bytes integer NOT NULL CHECK (retained_bytes BETWEEN 0 AND 8388608),
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (tenant_id,id),
  UNIQUE (tenant_id,sync_id),
  UNIQUE (tenant_id,run_id),
  UNIQUE (tenant_id,target_dataset_id),
  UNIQUE (tenant_id,target_name),
  FOREIGN KEY (tenant_id,sync_id) REFERENCES df.syncs(tenant_id,id),
  FOREIGN KEY (tenant_id,run_id,sync_id) REFERENCES df.sync_runs(tenant_id,id,sync_id),
  FOREIGN KEY (tenant_id,source_dataset_id) REFERENCES df.datasets(tenant_id,id),
  CHECK (target_dataset_id<>source_dataset_id),
  CHECK ((input_rows=0 AND retained_bytes=0) OR (input_rows>0 AND retained_bytes>0))
);
SELECT df.enable_tenant_rls('df.sync_initial_attempts', 'SELECT, INSERT');
-- No UPDATE / DELETE / TRUNCATE or fabricated success. The target ID is not
-- a dataset row. The runtime must validate the actual running queue lease
-- and complete input in the same short tenant transaction before INSERT.
