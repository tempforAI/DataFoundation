-- Audit sequence allocation and anchor guard: preserve previously published hashes.
-- Must run transactionally with the migration runner. Locks wait for pre-migration
-- writers/anchors to finish; no new writer may allocate an old-order seq thereafter.
LOCK TABLE df.audit_anchors, df.audit_log, df.access_log, df.audit_integrity_checks
  IN ACCESS EXCLUSIVE MODE;

-- Set sequences forward if a privileged pre-migration import had explicit seq values.
-- setval is not transactional, but advancing only leaves harmless sequence gaps.
SELECT setval('df.audit_log_seq',
              GREATEST((SELECT last_value FROM df.audit_log_seq),
                       coalesce((SELECT max(seq) FROM df.audit_log), 0),
                       coalesce((SELECT max(to_seq) FROM df.audit_anchors
                                  WHERE log_kind = 'operation'), 0)));
SELECT setval('df.access_log_seq',
              GREATEST((SELECT last_value FROM df.access_log_seq),
                       coalesce((SELECT max(seq) FROM df.access_log), 0),
                       coalesce((SELECT max(to_seq) FROM df.audit_anchors
                                  WHERE log_kind = 'access'), 0)));

ALTER TABLE df.audit_log ALTER COLUMN seq DROP DEFAULT;
ALTER TABLE df.access_log ALTER COLUMN seq DROP DEFAULT;

CREATE FUNCTION df.assign_audit_seq() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
BEGIN
  -- Same name as both old and new anchor_tenant. Hold to commit, and only then
  -- may another writer in this tenant/kind allocate its seq. Never trust a seq
  -- supplied by old code, SQL imports or a child table's leftover default.
  PERFORM pg_advisory_xact_lock(df.advisory_key(
    'audit_anchor:' || NEW.tenant_id::text || ':' || TG_ARGV[0]));
  NEW.seq := nextval(TG_ARGV[1]::regclass);
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.assign_audit_seq() FROM PUBLIC;
CREATE TRIGGER audit_log_assign_seq BEFORE INSERT ON df.audit_log
  FOR EACH ROW EXECUTE FUNCTION df.assign_audit_seq('operation', 'df.audit_log_seq');
-- PostgreSQL clones the parent's row trigger onto current and future partitions.
CREATE TRIGGER access_log_assign_seq BEFORE INSERT ON df.access_log
  FOR EACH ROW EXECUTE FUNCTION df.assign_audit_seq('access', 'df.access_log_seq');

-- A rolling upgrade can still have old anchor workers whose selection ignores an
-- ineligible low-seq row. Reject non-prefix anchor inserts in the database,
-- including old code that otherwise would advance the watermark past that row.
CREATE FUNCTION df.check_audit_anchor_prefix() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
DECLARE
  after_seq bigint;
  prior_digest bytea;
  first_seq bigint;
  last_seq bigint;
  eligible_count bigint;
  log_table regclass;
BEGIN
  IF NEW.log_kind = 'operation' THEN
    log_table := 'df.audit_log'::regclass;
  ELSIF NEW.log_kind = 'access' THEN
    log_table := 'df.access_log'::regclass;
  ELSE
    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'invalid audit log kind';
  END IF;
  PERFORM pg_advisory_xact_lock(df.advisory_key(
    'audit_anchor:' || NEW.tenant_id::text || ':' || NEW.log_kind));
  SELECT to_seq, digest INTO after_seq, prior_digest
    FROM df.audit_anchors WHERE tenant_id = NEW.tenant_id AND log_kind = NEW.log_kind
    ORDER BY to_seq DESC LIMIT 1;
  after_seq := coalesce(after_seq, 0);
  IF NEW.to_seq <= after_seq OR NEW.prev_digest IS DISTINCT FROM prior_digest THEN
    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'audit anchor is not the next chain entry';
  END IF;
  EXECUTE format('SELECT min(seq), max(seq), count(*) FROM %s
                  WHERE tenant_id = $1 AND seq > $2 AND seq <= $3', log_table)
       INTO first_seq, last_seq, eligible_count
       USING NEW.tenant_id, after_seq, NEW.to_seq;
  IF NEW.from_seq IS DISTINCT FROM first_seq OR NEW.to_seq IS DISTINCT FROM last_seq
     OR NEW.row_count IS DISTINCT FROM eligible_count THEN
    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'audit anchor skips committed rows';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.check_audit_anchor_prefix() FROM PUBLIC;
CREATE TRIGGER audit_anchor_check_prefix BEFORE INSERT ON df.audit_anchors
  FOR EACH ROW EXECUTE FUNCTION df.check_audit_anchor_prefix();

-- Check existing anchors' inter-range gaps against retained audit rows, not
-- numerical continuity: other tenants and rolled-back inserts legitimately
-- consume sequence values. Index probes cover only unanchored intervals.
-- Existing digests are never rewritten. Missing rows inside an anchor range
-- remain the digest verifier's responsibility.
CREATE FUNCTION df.audit_anchor_gap(p_tenant uuid, p_kind text)
RETURNS TABLE(anchor_id uuid, missing_seq bigint)
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, df AS $$
DECLARE
  log_table regclass;
BEGIN
  IF p_kind = 'operation' THEN
    log_table := 'df.audit_log'::regclass;
  ELSIF p_kind = 'access' THEN
    log_table := 'df.access_log'::regclass;
  ELSE
    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'invalid audit log kind';
  END IF;
  RETURN QUERY EXECUTE format(
    'SELECT a.id, gap.seq
       FROM (
         SELECT id, from_seq, to_seq,
                lag(to_seq, 1, 0::bigint) OVER (ORDER BY to_seq) AS previous_to
           FROM df.audit_anchors WHERE tenant_id = $1 AND log_kind = $2
       ) AS a
       CROSS JOIN LATERAL (
         SELECT seq FROM %s WHERE tenant_id = $1
          AND seq > a.previous_to AND seq < a.from_seq ORDER BY seq LIMIT 1
       ) AS gap
      ORDER BY a.to_seq LIMIT 1', log_table)
    USING p_tenant, p_kind;
END $$;
REVOKE ALL ON FUNCTION df.audit_anchor_gap(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.audit_anchor_gap(uuid, text) TO df_app;

-- Fail any old verifier's false "ok" before it can commit and log that result.
-- New verifier proactively returns/logs mismatch and does not hit this guard.
CREATE FUNCTION df.check_audit_integrity_ok() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
BEGIN
  IF NEW.status = 'ok' AND NEW.detail->>'log_kind' IN ('operation','access')
     AND EXISTS (SELECT 1 FROM df.audit_anchor_gap(
                   NEW.tenant_id, NEW.detail->>'log_kind')) THEN
    RAISE EXCEPTION USING ERRCODE = '23514',
      MESSAGE = 'audit integrity cannot be ok: retained rows outside anchor ranges';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.check_audit_integrity_ok() FROM PUBLIC;
CREATE TRIGGER audit_integrity_check_ok BEFORE INSERT ON df.audit_integrity_checks
  FOR EACH ROW EXECUTE FUNCTION df.check_audit_integrity_ok();

-- Make pre-existing uncovered retained rows visible immediately after migration.
-- This can't prove anything about historical audit data already purged; keep
-- published chain entries intact and alert rather than inventing old hashes.
DO $$
DECLARE detected bigint;
BEGIN
  INSERT INTO df.audit_integrity_checks
    (tenant_id, status, anchors_checked, first_bad_anchor_id, detail)
  SELECT scopes.tenant_id, 'mismatch', 0, gap.anchor_id,
         jsonb_build_object('log_kind', scopes.log_kind,
                            'reason', 'historical_unanchored_seq',
                            'missing_seq', gap.missing_seq)
    FROM (SELECT DISTINCT tenant_id, log_kind FROM df.audit_anchors) scopes
    CROSS JOIN LATERAL df.audit_anchor_gap(scopes.tenant_id, scopes.log_kind) gap;
  GET DIAGNOSTICS detected = ROW_COUNT;
  IF detected > 0 THEN
    RAISE WARNING 'audit anchor migration detected retained gaps in % tenant/kind chains', detected;
  END IF;
END $$;
