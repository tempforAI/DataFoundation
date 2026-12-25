-- Historical quality results have no execution witness. Preserve them unchanged;
-- only new bound results may ever be eligible for a current-snapshot decision.
ALTER TABLE df.quality_rules
  ADD CONSTRAINT quality_rules_bound_dataset_key UNIQUE (tenant_id,id,dataset_id);
ALTER TABLE df.quality_results
  ADD COLUMN binding_version smallint,
  ADD COLUMN bound_dataset_id uuid,
  ADD COLUMN rule_updated_at timestamptz,
  ADD COLUMN dataset_updated_at timestamptz,
  ADD COLUMN policy_version bigint,
  ADD COLUMN org_authz_version bigint,
  ADD COLUMN job_attempt integer,
  ADD COLUMN binding_sha256 text,
  ADD COLUMN source_identity_sha256 text,
  ADD CONSTRAINT quality_result_binding_shape CHECK (
    CASE WHEN binding_version IS NULL THEN
      num_nonnulls(bound_dataset_id,rule_updated_at,dataset_updated_at,policy_version,
                   org_authz_version,
                   job_attempt,binding_sha256,source_identity_sha256)=0
    ELSE coalesce(
      binding_version=1 AND bound_dataset_id=dataset_id
      AND rule_updated_at IS NOT NULL AND dataset_updated_at IS NOT NULL
      AND policy_version>=0 AND org_authz_version>=0 AND job_attempt>0
      AND binding_sha256 ~ '^[0-9a-f]{64}$' AND job_id IS NOT NULL
      AND snapshot_id>0 AND duration_ms>=0 AND finished_at>=started_at
      AND sample_keys='[]'::jsonb
      AND CASE WHEN status='error' THEN
        violations IS NULL AND total IS NULL AND ratio IS NULL
        AND source_identity_sha256 IS NULL
        AND error_code IN ('quality_source_unavailable','quality_result_invalid')
      ELSE
        source_identity_sha256 IS NOT NULL
        AND source_identity_sha256 ~ '^[0-9a-f]{64}$'
        AND violations>=0 AND total>=0 AND error_code=''
        AND (ratio IS NULL OR (ratio>=0 AND ratio<=1))
      END, false)
    END
  ),
  ADD CONSTRAINT quality_result_bound_dataset_fk
    FOREIGN KEY (tenant_id,rule_id,bound_dataset_id)
    REFERENCES df.quality_rules(tenant_id,id,dataset_id);
CREATE UNIQUE INDEX quality_results_bound_job_uidx
  ON df.quality_results(tenant_id,job_id) WHERE binding_version=1;
CREATE INDEX quality_results_bound_current_idx
  ON df.quality_results(tenant_id,dataset_id,snapshot_id,rule_id,finished_at DESC)
  WHERE binding_version=1;
