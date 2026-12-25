-- 0015_source_object_identity.sql: dedicated, nullable discovery evidence; no legacy backfill.
ALTER TABLE df.source_objects ADD COLUMN native_identity jsonb;
ALTER TABLE df.source_objects ADD CONSTRAINT source_objects_native_identity_shape CHECK (
  native_identity IS NULL OR COALESCE(
    jsonb_typeof(native_identity) = 'object'
    AND native_identity ?& ARRAY['driver','system_identifier','database_oid','relation_oid','config_version']
    AND (native_identity - ARRAY['driver','system_identifier','database_oid','relation_oid','config_version']::text[]) = '{}'::jsonb
    AND native_identity->>'driver' = 'postgresql'
    AND CASE WHEN jsonb_typeof(native_identity->'system_identifier') = 'string'
      AND native_identity->>'system_identifier' ~ '^[1-9][0-9]{0,19}$'
      THEN (native_identity->>'system_identifier')::numeric BETWEEN 1 AND 18446744073709551615
      ELSE false END
    AND CASE WHEN jsonb_typeof(native_identity->'database_oid') = 'number'
      AND native_identity->>'database_oid' ~ '^[1-9][0-9]{0,9}$'
      THEN (native_identity->>'database_oid')::bigint BETWEEN 1 AND 4294967295
      ELSE false END
    AND CASE WHEN jsonb_typeof(native_identity->'relation_oid') = 'number'
      AND native_identity->>'relation_oid' ~ '^[1-9][0-9]{0,9}$'
      THEN (native_identity->>'relation_oid')::bigint BETWEEN 1 AND 4294967295
      ELSE false END
    AND CASE WHEN jsonb_typeof(native_identity->'config_version') = 'number'
      AND native_identity->>'config_version' ~ '^[1-9][0-9]{0,9}$'
      THEN (native_identity->>'config_version')::bigint BETWEEN 1 AND 2147483647
      ELSE false END,
    false
  )
);
