-- 0016_agent_result_watermarks.sql: prevent expired same-turn codes from being reassigned.
-- Existing writers cannot insert/delete results between the seed and trigger installation.
LOCK TABLE df.agent_results IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE df.agent_result_watermarks (
  tenant_id        uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  turn_digest      bytea NOT NULL CHECK (octet_length(turn_digest) = 32),
  highest_code     smallint NOT NULL CHECK (highest_code BETWEEN 1 AND 20),
  PRIMARY KEY (tenant_id, turn_digest)
);
SELECT df.enable_tenant_rls('df.agent_result_watermarks', 'SELECT, INSERT, UPDATE');

-- Seed from surviving codes and distinct successful gateway calls in retained audit.
-- The separate tool-level audit has no query_id and is not counted twice.
WITH evidence AS (
  SELECT tenant_id, user_id::text AS member, turn_id,
         max(substring(code FROM 2)::smallint) AS highest
    FROM df.agent_results GROUP BY tenant_id, user_id, turn_id
  UNION ALL
  SELECT tenant_id, principal_id AS member, agent_turn_id AS turn_id,
         least(20, count(DISTINCT query_id))::smallint AS highest
    FROM df.access_log
   WHERE channel = 'agent' AND principal_kind = 'member' AND status = 'ok'
     AND agent_tool IN ('sql_query','metric_query') AND query_id IS NOT NULL
     AND agent_turn_id IS NOT NULL
     AND principal_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
   GROUP BY tenant_id, principal_id, agent_turn_id
)
INSERT INTO df.agent_result_watermarks(tenant_id, turn_digest, highest_code)
SELECT tenant_id,
       sha256(convert_to('df.agent_result:v1:' || tenant_id::text || ':' || member || ':' || turn_id::text,'UTF8')),
       max(highest)
  FROM evidence GROUP BY tenant_id, member, turn_id;

-- Do not permit resetting/rekeying counters through the application role.
CREATE FUNCTION df.agent_result_watermark_monotone() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.highest_code <> 1 THEN
      RAISE EXCEPTION 'invalid first result counter' USING ERRCODE = '23514';
    END IF;
  ELSIF NEW.tenant_id <> OLD.tenant_id OR NEW.turn_digest <> OLD.turn_digest
     OR NEW.highest_code <> OLD.highest_code + 1 THEN
    RAISE EXCEPTION 'invalid result counter transition' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.agent_result_watermark_monotone() FROM PUBLIC;
CREATE TRIGGER agent_result_watermark_monotone
  BEFORE INSERT OR UPDATE ON df.agent_result_watermarks
  FOR EACH ROW EXECUTE FUNCTION df.agent_result_watermark_monotone();

-- Invoker rights, ordinary tenant RLS. Even an old running writer cannot reuse a
-- deleted code. The counter update rolls back with the result and access audit.
CREATE FUNCTION df.agent_result_advance() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, df AS $$
DECLARE
  v_digest bytea;
  v_code smallint;
BEGIN
  v_digest := sha256(convert_to('df.agent_result:v1:' || NEW.tenant_id::text || ':' || NEW.user_id::text || ':' || NEW.turn_id::text,'UTF8'));
  v_code := substring(NEW.code FROM 2)::smallint;
  IF v_code = 1 THEN
    INSERT INTO df.agent_result_watermarks(tenant_id,turn_digest,highest_code)
      VALUES(NEW.tenant_id,v_digest,1) ON CONFLICT DO NOTHING;
  ELSE
    UPDATE df.agent_result_watermarks SET highest_code = v_code
      WHERE tenant_id = NEW.tenant_id AND turn_digest = v_digest AND highest_code = v_code - 1;
  END IF;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'result number already used or out of sequence' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION df.agent_result_advance() FROM PUBLIC;
CREATE TRIGGER agent_result_advance BEFORE INSERT ON df.agent_results
  FOR EACH ROW EXECUTE FUNCTION df.agent_result_advance();
CREATE INDEX agent_results_tenant_expiry_idx ON df.agent_results (tenant_id, expires_at);
