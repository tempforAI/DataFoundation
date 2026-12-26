-- 0018: forward-only rotation epoch metadata and envelope write fencing.
-- Migration DOES NOT adopt the legacy key, backfill a canary, activate an epoch,
-- rewrap data or assert that old nodes drained. The initial phase preserves
-- legacy writes until a future explicitly authorized and verified coordinator.
CREATE TABLE df.key_epoch_canaries (
  kek_id integer PRIMARY KEY CHECK (kek_id >= 1),
  version integer NOT NULL CHECK (version = 1),
  wrapped_dek bytea NOT NULL CHECK (octet_length(wrapped_dek) = 48),
  dek_nonce bytea NOT NULL CHECK (octet_length(dek_nonce) = 12),
  nonce bytea NOT NULL CHECK (octet_length(nonce) = 12),
  ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) = 51),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
-- Fixed public canary plaintext only, authenticated with the deterministic
-- name 'master_key_canary' for epoch 1, 'master_key_canary_epoch_<n>' otherwise.
-- No business payload, key bytes or secret names enter this registry.
REVOKE ALL ON df.key_epoch_canaries FROM PUBLIC, df_app;
GRANT SELECT ON df.key_epoch_canaries TO df_app;

CREATE TABLE df.key_epoch_state (
  singleton boolean PRIMARY KEY CHECK (singleton),
  phase text NOT NULL CHECK (phase IN ('legacy_unverified','stable','prepared','rewrapping','verified')),
  active_kek_id integer REFERENCES df.key_epoch_canaries(kek_id),
  other_kek_id integer REFERENCES df.key_epoch_canaries(kek_id),
  generation bigint NOT NULL CHECK (generation >= 1),
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT key_epoch_state_shape CHECK (
    (phase = 'legacy_unverified' AND active_kek_id IS NULL AND other_kek_id IS NULL AND generation = 1)
    OR (phase = 'stable' AND active_kek_id IS NOT NULL AND other_kek_id IS NULL)
    OR (phase = 'prepared' AND active_kek_id IS NOT NULL AND other_kek_id IS NOT NULL
        AND other_kek_id::bigint = active_kek_id::bigint + 1)
    OR (phase IN ('rewrapping','verified') AND active_kek_id IS NOT NULL AND other_kek_id IS NOT NULL
        AND other_kek_id::bigint = active_kek_id::bigint - 1)
  )
);
INSERT INTO df.key_epoch_state(singleton,phase,generation) VALUES(true,'legacy_unverified',1);
REVOKE ALL ON df.key_epoch_state FROM PUBLIC, df_app;
GRANT SELECT ON df.key_epoch_state TO df_app;

-- The future operator must still prove every external prerequisite. Enforce
-- only legal forward state transitions and a strictly advancing generation
-- here, so an ordinary operator CAS cannot skip a step or reset the fence.
CREATE FUNCTION df.key_epoch_state_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'key epoch state cannot be removed' USING ERRCODE = '23514';
  END IF;
  IF NEW.singleton IS DISTINCT FROM OLD.singleton OR NEW.generation <> OLD.generation + 1 THEN
    RAISE EXCEPTION 'invalid key epoch generation' USING ERRCODE = '23514';
  END IF;
  IF NOT COALESCE((
      (OLD.phase = 'legacy_unverified' AND NEW.phase = 'stable' AND NEW.active_kek_id = 1)
      OR (OLD.phase = 'stable' AND NEW.phase = 'prepared' AND NEW.active_kek_id = OLD.active_kek_id)
      OR (OLD.phase = 'prepared' AND NEW.phase = 'stable' AND NEW.active_kek_id = OLD.active_kek_id)
      OR (OLD.phase = 'prepared' AND NEW.phase = 'rewrapping' AND NEW.active_kek_id = OLD.other_kek_id
          AND NEW.other_kek_id = OLD.active_kek_id)
      OR (OLD.phase = 'rewrapping' AND NEW.phase = 'verified' AND NEW.active_kek_id = OLD.active_kek_id
          AND NEW.other_kek_id = OLD.other_kek_id)
      OR (OLD.phase = 'verified' AND NEW.phase = 'stable' AND NEW.active_kek_id = OLD.active_kek_id)
  ), false) THEN
    RAISE EXCEPTION 'invalid key epoch transition' USING ERRCODE = '23514';
  END IF;
  NEW.changed_at := clock_timestamp();
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.key_epoch_state_transition() FROM PUBLIC;
CREATE TRIGGER key_epoch_state_transition BEFORE UPDATE OR DELETE ON df.key_epoch_state
  FOR EACH ROW EXECUTE FUNCTION df.key_epoch_state_transition();

CREATE FUNCTION df.key_epoch_canary_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
BEGIN
  RAISE EXCEPTION 'epoch canary immutable' USING ERRCODE = '23514';
END $$;
REVOKE ALL ON FUNCTION df.key_epoch_canary_immutable() FROM PUBLIC;
CREATE TRIGGER key_epoch_canary_immutable BEFORE UPDATE ON df.key_epoch_canaries
  FOR EACH ROW EXECUTE FUNCTION df.key_epoch_canary_immutable();

-- Once initialized, a new or changed envelope must carry the active epoch.
-- Read the singleton under FOR SHARE until the caller commits or rolls back.
-- The future activation coordinator locks it exclusively with an expected
-- generation, outside network IO and without waiting on tenant row locks.
-- The fence cannot check cryptography or distinguish an arbitrary wrong key
-- deliberately labelled with a correct epoch: the trusted writer must use the
-- separately verified canary/keyring. No trigger modifies tenant/business data.
CREATE FUNCTION df.require_active_key_epoch(p_epoch integer) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
DECLARE
  v_phase text;
  v_active integer;
BEGIN
  SELECT phase,active_kek_id INTO v_phase,v_active
    FROM df.key_epoch_state WHERE singleton=true FOR SHARE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'key epoch state unavailable' USING ERRCODE = '23514';
  END IF;
  IF v_phase = 'legacy_unverified' THEN
    RETURN;
  END IF;
  IF p_epoch IS NULL OR p_epoch IS DISTINCT FROM v_active THEN
    RAISE EXCEPTION 'write key epoch not active' USING ERRCODE = '23514';
  END IF;
END $$;
REVOKE ALL ON FUNCTION df.require_active_key_epoch(integer) FROM PUBLIC;

-- These fixed SECURITY DEFINER trigger wrappers only read the platform epoch
-- via the private helper. They do not read other tenant rows, execute dynamic
-- SQL, mutate any table or grant privileges. Original per-table RLS remains.
CREATE FUNCTION df.platform_envelope_epoch_fence() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    PERFORM df.require_active_key_epoch(NEW.kek_id);
  ELSIF ROW(NEW.name,NEW.version,NEW.alg,NEW.kek_id,NEW.wrapped_dek,NEW.dek_nonce,NEW.nonce,NEW.ciphertext)
        IS DISTINCT FROM ROW(OLD.name,OLD.version,OLD.alg,OLD.kek_id,OLD.wrapped_dek,OLD.dek_nonce,OLD.nonce,OLD.ciphertext) THEN
    PERFORM df.require_active_key_epoch(NEW.kek_id);
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.platform_envelope_epoch_fence() FROM PUBLIC;
CREATE TRIGGER platform_envelope_epoch_fence BEFORE INSERT OR UPDATE ON df.platform_secrets
  FOR EACH ROW EXECUTE FUNCTION df.platform_envelope_epoch_fence();

CREATE FUNCTION df.tenant_envelope_epoch_fence() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    PERFORM df.require_active_key_epoch(NEW.kek_id);
  ELSIF ROW(NEW.id,NEW.tenant_id,NEW.owner_kind,NEW.owner_id,NEW.version,NEW.alg,NEW.kek_id,
            NEW.wrapped_dek,NEW.dek_nonce,NEW.nonce,NEW.ciphertext)
        IS DISTINCT FROM ROW(OLD.id,OLD.tenant_id,OLD.owner_kind,OLD.owner_id,OLD.version,OLD.alg,OLD.kek_id,
            OLD.wrapped_dek,OLD.dek_nonce,OLD.nonce,OLD.ciphertext) THEN
    PERFORM df.require_active_key_epoch(NEW.kek_id);
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.tenant_envelope_epoch_fence() FROM PUBLIC;
CREATE TRIGGER tenant_envelope_epoch_fence BEFORE INSERT OR UPDATE ON df.sealed_secrets
  FOR EACH ROW EXECUTE FUNCTION df.tenant_envelope_epoch_fence();

CREATE FUNCTION df.identity_envelope_epoch_fence() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
BEGIN
  -- A state row with no material has no envelope to fence. Existing full
  -- NULL-shape constraint still applies, including deliberate erasure.
  IF NEW.identity_material_kek_id IS NULL THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'INSERT' THEN
    PERFORM df.require_active_key_epoch(NEW.identity_material_kek_id);
  ELSIF ROW(NEW.tenant_id,NEW.master_sync_id,NEW.identity_digest,NEW.identity_material_version,
            NEW.identity_material_source_dataset_id,NEW.identity_material_config_digest,
            NEW.identity_material_run_id,NEW.identity_material_job_id,NEW.identity_material_kek_id,
            NEW.identity_material_wrapped_dek,NEW.identity_material_dek_nonce,
            NEW.identity_material_nonce,NEW.identity_material_ciphertext)
        IS DISTINCT FROM ROW(OLD.tenant_id,OLD.master_sync_id,OLD.identity_digest,OLD.identity_material_version,
            OLD.identity_material_source_dataset_id,OLD.identity_material_config_digest,
            OLD.identity_material_run_id,OLD.identity_material_job_id,OLD.identity_material_kek_id,
            OLD.identity_material_wrapped_dek,OLD.identity_material_dek_nonce,
            OLD.identity_material_nonce,OLD.identity_material_ciphertext) THEN
    PERFORM df.require_active_key_epoch(NEW.identity_material_kek_id);
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.identity_envelope_epoch_fence() FROM PUBLIC;
CREATE TRIGGER identity_envelope_epoch_fence BEFORE INSERT OR UPDATE ON df.master_sync_state
  FOR EACH ROW EXECUTE FUNCTION df.identity_envelope_epoch_fence();

CREATE INDEX master_sync_state_epoch_idx ON df.master_sync_state(tenant_id,identity_material_kek_id)
  WHERE identity_material_kek_id IS NOT NULL;
