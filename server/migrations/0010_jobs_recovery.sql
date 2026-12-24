-- 0010_jobs_recovery.sql:修复重试/恢复与去重键的竞争(08 §8.3–§8.8);不改 0001–0009。
-- 唯一待认领的后继触发与一个已认领过的重试可以并存,两条的载荷、幂等键和尝试次数都保留。
DROP INDEX df.df_jobs_dedupe_uidx;
CREATE UNIQUE INDEX df_jobs_dedupe_uidx ON df.df_jobs (dedupe_key)
  WHERE status = 'pending' AND attempts = 0;
CREATE INDEX df_jobs_running_dedupe_idx ON df.df_jobs (dedupe_key, locked_until)
  WHERE status = 'running' AND dedupe_key IS NOT NULL;

-- 不同任务行可能共享去重键:只用行锁不能防止同一定义同时被认领。
-- 先选候选并锁行,再以去重键争事务级咨询锁,随后用新的语句快照核对仍有效的租约。
-- df_app 的平台事务采用 Read Committed;拒绝无法刷新语句快照的更强隔离级别。
CREATE OR REPLACE FUNCTION df.claim_job(p_kinds text[], p_tenant_running_limit integer, p_locked_by text)
RETURNS TABLE (id uuid, tenant_id uuid, kind text, target_id uuid, payload jsonb, attempts integer, max_attempts integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
DECLARE c record; skipped uuid[] := ARRAY[]::uuid[];
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed'
     AND current_setting('transaction_isolation') <> 'read uncommitted' THEN
    RAISE EXCEPTION 'df.claim_job 须使用 Read Committed';
  END IF;
  LOOP
    SELECT j.id, j.dedupe_key INTO c
      FROM df.df_jobs AS j
      JOIN df.tenants AS t ON t.id = j.tenant_id AND t.status = 'active'
     WHERE j.kind = ANY (p_kinds) AND NOT (j.id = ANY (skipped))
       AND ((j.status = 'pending' AND j.run_at <= clock_timestamp())
         OR (j.status = 'running' AND j.locked_until < clock_timestamp()))
       AND (SELECT count(*) FROM df.df_jobs AS r
             WHERE r.tenant_id = j.tenant_id AND r.status = 'running'
               AND r.locked_until >= clock_timestamp()) < p_tenant_running_limit
       AND (j.dedupe_key IS NULL OR NOT EXISTS (
             SELECT 1 FROM df.df_jobs AS r
              WHERE r.dedupe_key = j.dedupe_key AND r.id <> j.id
                AND r.status = 'running' AND r.locked_until >= clock_timestamp()))
     ORDER BY j.priority DESC, j.run_at, j.id
     LIMIT 1 FOR UPDATE OF j SKIP LOCKED;
    IF NOT FOUND THEN RETURN; END IF;
    IF c.dedupe_key IS NOT NULL THEN
      IF NOT pg_try_advisory_xact_lock(df.advisory_key('jobs_claim_dedupe:' || c.dedupe_key)) THEN
        skipped := array_append(skipped, c.id);
        CONTINUE;
      END IF;
      IF EXISTS (
        SELECT 1 FROM df.df_jobs AS r
         WHERE r.dedupe_key = c.dedupe_key AND r.id <> c.id
           AND r.status = 'running' AND r.locked_until >= clock_timestamp()
      ) THEN
        skipped := array_append(skipped, c.id);
        CONTINUE;
      END IF;
    END IF;
    RETURN QUERY
      UPDATE df.df_jobs AS j
         SET status = 'running', attempts = j.attempts + 1, locked_by = p_locked_by,
             locked_until = clock_timestamp() + interval '2 minutes', heartbeat_at = clock_timestamp(),
             started_at = coalesce(j.started_at, clock_timestamp()), updated_at = clock_timestamp()
       WHERE j.id = c.id
      RETURNING j.id, j.tenant_id, j.kind, j.target_id, j.payload, j.attempts, j.max_attempts;
    RETURN;
  END LOOP;
END $$;
REVOKE ALL ON FUNCTION df.claim_job(text[], integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.claim_job(text[], integer, text) TO df_app;

-- 同宿主可以有多个独立活执行器。在其进程心跳仍新鲜、任务租约仍有效时不偷取任务；
-- 无心跳/心跳已过期或租约已过期的本机遗留任务才放回。已认领次数保持不变。
CREATE OR REPLACE FUNCTION df.release_host_jobs(p_host text) RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, df AS $$
  WITH r AS (
    UPDATE df.df_jobs AS j
       SET status = 'pending', locked_by = '', locked_until = NULL, updated_at = clock_timestamp()
     WHERE j.status = 'running' AND split_part(j.locked_by, ':', 1) = p_host
       AND (j.locked_until < clock_timestamp() OR NOT EXISTS (
         SELECT 1 FROM df.df_worker_heartbeats AS h
          WHERE h.worker_id = j.locked_by
            AND h.beat_at >= clock_timestamp() - interval '90 seconds'))
    RETURNING 1)
  SELECT count(*)::integer FROM r;
$$;
REVOKE ALL ON FUNCTION df.release_host_jobs(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION df.release_host_jobs(text) TO df_app;
