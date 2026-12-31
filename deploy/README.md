# P1-19 deployment candidate

Development-only, independent DataFoundation deployment candidate. Not a release or evidence of completed Docker deployment.

## Build and configuration

- Docker Engine ≥26 and Compose ≥2.30 are required. Pinned public image digests and hash-locked dependencies are used.
- Official mysql_scanner statically includes LGPL-2.1 MariaDB Connector/C; pymssql and certifi also have pending exceptions. Release builds fail closed. DF_DEV_ONLY=1 explicitly selects a development-only build; do not distribute it.
- Development build: docker build -f deploy/Dockerfile --build-arg DF_DEV_ONLY=1 -t datafoundation:0.1.0 .
- scripts/init-env.sh --example prints placeholders. Run scripts/init-env.sh once or use its noninteractive arguments. It refuses overwrite, generates independent random master and backup keys and PostgreSQL passwords, mode 0600, without printing secrets. Preserve keys offline.
- The data volume is dedicated; df-init sets root and children UID/GID 10001, mode 0700. Create host backups/exports with appropriate ownership UID/GID 10001 and restrictive permissions. Do not share main application DB, credentials, networks or volumes.
- Select tier 1 for the current candidate. Tier 2/3 and object storage operational verification are not claimed.

## HTTPS and separation

DF bundled HTTPS maps host 8780/8743 to container 80/443 by default, separate from the main application's 80/443. On a dedicated machine explicitly set DF_CADDY_HTTP_PORT/DF_CADDY_HTTPS_PORT to 80/443 if free. On a shared machine use independent public port forwarding or a separate TLS reverse proxy. Set DF_PUBLIC_URL to the address browsers actually use, including nonstandard port if applicable. Caddy ACME requires a publicly reachable challenge path on 80/443 for the domain; defaults alone do not guarantee issuance. Without a verified certificate/forwarding path, do not enable or claim HTTPS service ready. Never disable TLS verification.

The metadata PostgreSQL port is unpublished. Server and worker use distinct mount permissions and explicit CPU/memory limits; static configuration is not runtime isolation evidence.

## Operations

df-admin provides init-dirs, check-config, migrate/check, health, doctor/status; engine selftest and pairing commands reuse their verified engine/bridge implementations. Pairing reset/rotation requires explicit --yes. Rotation may require restarting/reloading login context. Operations contact trusted endpoints only when explicitly invoked by the operator.

Tier-1 local backup uses a PostgreSQL exported repeatable-read snapshot for pg_dump; local files are copied afterward. Each payload uses authenticated 4 MiB AES-256-GCM frames, manifest HMAC/digest verification and atomic publication. incoming, tmp, master key and dotenv are excluded. Restore requires a verified same-master-key backup, stopped services and explicit confirmation.

Restore implementation note: true PostgreSQL 16.2 pg_restore --clean was observed dropping a partition child index before its parent and failing. The phase-one candidate generates authenticated archive SQL with pg_restore, omits independently DBA-owned vector after exact target version verification, rejects foreign schemas/public relations, and executes DROP SCHEMA df CASCADE plus restored SQL in one psql --single-transaction with ON_ERROR_STOP. Only an independently verified DF database is eligible. This deviation requires review before release. An interrupted or ambiguous restore leaves a startup marker; inspect retained old/new file generations and database state before clearing it. Never restart automatically on failure.

Use scripts/backup.sh or scripts/restore.sh df-... --yes only on a deliberately selected DataFoundation deployment. The scripts do not operate on ZenS. Pre-verify before stopping services. Actual Docker restore mount, future file/lake deletion handlers, object storage, lake orphan cleanup and remote backup retention policy remain to be validated/implemented. Synthetic backup/restore is not full production backup acceptance.

## Joint configuration

deploy/joint/check.py renders independent synthetic named projects via actual Compose and checks disjoint network/volume/host-port sets. JOINT_ZENS_DIR is a separate read-only main-program checkout/release config directory. Optional JOINT_ZENS_IMAGE_TAG selects approved prebuilt main backend/agent tags without source builds. JOINT_* remains confined to joint overlays and runner. No actual production environment is imported.

Joint overlays are configuration-only here. Running requires real Docker, separately reachable trusted HTTPS origins/CA configuration, and synthetic data. The fault proxy is joint-only. Browser E2E and failure injection are not verified in this VM.

## Evidence and blockers

Exact candidate 533/533 source blobs verified; actual official Docker CLI 28.3.3/Compose 2.39.4 config, 91 env variables/six combos, D8 5×4 formal configs after fixing host-port conflict, real PostgreSQL 16.2/pgvector 0.8.2. Native private mount boot verified all five readiness checks and HTTP 200/200/401; not a Docker service run. Real Docker daemon and Compose execution are unavailable. Formal release remains blocked by licensing and phased functionality.

### Authenticated local retention and on-demand audit

Run `scripts/backup.sh daily` for the operator-managed daily schedule, or
`scripts/backup.sh pre-upgrade` / `pre-migration` before those operations.
With no purpose argument, backups are protected manual generations. In the
tools profile, `df-admin backup prune --keep-daily 7 --keep-weekly 4 --keep-monthly 6`
is a dry run; review the list and use `--yes` to delete only authenticated daily
generations outside the retained windows. UTC is default; specify the business
IANA zone with `--timezone`. Any damaged backup blocks pruning. Legacy, manual,
pre-upgrade and pre-migration generations are never automatically removed;
keep protected upgrade backups until at least 30 days after a verified
successful later upgrade. This conservative rule requires operator lifecycle
management; remote retention is not implemented. The software does not install
or enable a cron job or systemd timer.
`df-admin audit verify` immediately verifies both operation and access chains
across local tenants, records receipts, and exits nonzero for mismatch/error.

#### Optional host cron example (disabled documentation)

An already-authorized host operator may choose to configure the existing
daily command in that account's user crontab; the example has no system-crontab
username field. All lines are comments and do not install, enable or run anything.

Before opting in, confirm a working, deliberately selected deployment with the
existing `deploy/.env`, configured backup key, reachable metadata database and
sufficient backup space. Docker Engine and Compose must be available to that
account in cron's noninteractive environment. Use only its existing authorized
access; this example grants no Docker access or additional file permissions.
Do not copy `.env` contents or keys into the crontab.

Replace the absolute-path placeholder before use. The `0 2` fields mean daily
02:00 in the cron scheduler's configured timezone. The operator must verify
that it is the intended business IANA zone (`<BUSINESS_IANA_TIMEZONE>`),
including its daylight-saving behavior. Setting `TZ` only for the command is
not a substitute for verifying the scheduler's timezone.

```cron
# User crontab of the already-authorized host operator; disabled template.
# Business scheduler timezone: <BUSINESS_IANA_TIMEZONE> (verify on this host).
# 0 2 * * * "/ABSOLUTE/PATH/TO/DataFoundation/scripts/backup.sh" daily
```

Keep failure reporting connected to the host's existing monitoring; any nonzero
exit is a backup failure, not success. Do not discard errors or append automatic
pruning, restore or permission-changing commands. This is a scheduling example
only, not evidence that a scheduled backup has run or that production backup
and restore acceptance is complete.
