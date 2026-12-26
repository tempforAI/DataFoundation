-- 0013_ai_usage_reservations.sql: cross-process model quota admission, forward-only.
-- Unknown provider outcomes retain reserved budget, not fabricated usage.
CREATE TABLE df.ai_usage_reservations (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES df.tenants(id) ON DELETE CASCADE,
  user_id         uuid NOT NULL,
  request_id      uuid NOT NULL,
  reserved_tokens integer NOT NULL CHECK (reserved_tokens BETWEEN 1 AND 2000000),
  status          text NOT NULL DEFAULT 'active' CHECK (status IN ('active','uncertain')),
  created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at      timestamptz NOT NULL,
  CONSTRAINT ai_usage_reservations_ttl CHECK (
    expires_at > created_at AND expires_at <= created_at + interval '5 minutes')
);
CREATE INDEX ai_usage_reservation_tenant_time_idx
  ON df.ai_usage_reservations (tenant_id, created_at);
CREATE INDEX ai_usage_reservation_user_time_idx
  ON df.ai_usage_reservations (tenant_id, user_id, created_at);
SELECT df.enable_tenant_rls('df.ai_usage_reservations', 'SELECT, INSERT, UPDATE, DELETE');
