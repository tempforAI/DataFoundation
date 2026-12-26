-- 0012_master_sync_identity.sql: forward-only master-sync retry proof and optional
-- sealed identification material. Previous rows remain NULL and cannot be inverted.
ALTER TABLE df.master_sync_runs
  ADD COLUMN source_fingerprint bytea
    CHECK (source_fingerprint IS NULL OR octet_length(source_fingerprint) = 32);

ALTER TABLE df.master_sync_state
  ADD COLUMN identity_material_version integer,
  ADD COLUMN identity_material_source_dataset_id uuid,
  ADD COLUMN identity_material_config_digest bytea,
  ADD COLUMN identity_material_run_id uuid,
  ADD COLUMN identity_material_job_id uuid,
  ADD COLUMN identity_material_kek_id integer,
  ADD COLUMN identity_material_wrapped_dek bytea,
  ADD COLUMN identity_material_dek_nonce bytea,
  ADD COLUMN identity_material_nonce bytea,
  ADD COLUMN identity_material_ciphertext bytea,
  ADD CONSTRAINT master_sync_identity_material_shape CHECK (
    (identity_material_version IS NULL
      AND identity_material_source_dataset_id IS NULL
      AND identity_material_config_digest IS NULL AND identity_material_run_id IS NULL
      AND identity_material_job_id IS NULL AND identity_material_kek_id IS NULL
      AND identity_material_wrapped_dek IS NULL AND identity_material_dek_nonce IS NULL
      AND identity_material_nonce IS NULL AND identity_material_ciphertext IS NULL)
    OR
    (identity_material_version IS NOT NULL AND identity_material_version = 1
      AND identity_material_source_dataset_id IS NOT NULL
      AND identity_material_config_digest IS NOT NULL
      AND octet_length(identity_material_config_digest) = 32
      AND identity_material_run_id IS NOT NULL AND identity_material_job_id IS NOT NULL
      AND identity_material_kek_id IS NOT NULL AND identity_material_kek_id >= 1
      AND identity_material_wrapped_dek IS NOT NULL
      AND octet_length(identity_material_wrapped_dek) = 48
      AND identity_material_dek_nonce IS NOT NULL AND octet_length(identity_material_dek_nonce) = 12
      AND identity_material_nonce IS NOT NULL AND octet_length(identity_material_nonce) = 12
      AND identity_material_ciphertext IS NOT NULL
      AND octet_length(identity_material_ciphertext) BETWEEN 16 AND 1048576)
  );

-- Existing tenant RLS and df_app grants apply to the new columns, no new privilege bypass.
