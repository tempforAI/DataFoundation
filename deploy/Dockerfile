# syntax=docker/dockerfile:1
# Build from repository root: docker build -f deploy/Dockerfile --build-arg DF_DEV_ONLY=1 -t datafoundation:0.1.0 .
# Release builds fail closed while documented dependency licensing decisions remain unresolved.
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS web
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS deps
# Official PostgreSQL APT signing key; use signed repository metadata, not an unsigned package.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg && \
    mkdir -p /etc/apt/keyrings && \
    curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /tmp/pgdg.asc && \
    gpg --batch --show-keys --with-colons /tmp/pgdg.asc | grep -q B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8 && \
    gpg --batch --dearmor -o /etc/apt/keyrings/pgdg.gpg /tmp/pgdg.asc && \
    . /etc/os-release && \
    printf 'deb [signed-by=/etc/apt/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt %s-pgdg main\n' "$VERSION_CODENAME" > /etc/apt/sources.list.d/pgdg.list && \
    apt-get update && apt-get install -y --no-install-recommends postgresql-client-16 tini && \
    apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* /tmp/pgdg.asc
COPY server/requirements.lock /tmp/requirements.lock
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock

FROM deps AS duckdb-ext
ARG TARGETARCH
ARG DF_DEV_ONLY=0
COPY deploy/duckdb-extensions.lock deploy/duckdb-extensions.linux_arm64.lock /build/locks/
COPY deploy/install-extensions.py /build/install-extensions.py
RUN /opt/venv/bin/python /build/install-extensions.py --arch "$TARGETARCH" --dev-only "$DF_DEV_ONLY" --locks /build/locks --output /opt/df/duckdb_extensions

FROM deps AS runtime
ARG DF_DEV_ONLY=0
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown
LABEL org.opencontainers.image.version="0.1.0" org.opencontainers.image.revision="$VCS_REF" \
      org.opencontainers.image.created="$BUILD_DATE" org.datafoundation.duckdb="2.0.1" \
      org.datafoundation.ducklake="08089b16dc" org.datafoundation.sqlglot="30.40.0" \
      org.datafoundation.protocol="1.0" org.datafoundation.development-only="$DF_DEV_ONLY"
ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH="/opt/df/server" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DF_DUCKDB_EXTENSION_DIR="/opt/df/duckdb_extensions"
RUN groupadd --gid 10001 df && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin df && \
    mkdir -p /opt/df/server /data /backups /exports && chown 10001:10001 /data /backups /exports
COPY server/datafoundation /opt/df/server/datafoundation
COPY server/migrations /opt/df/server/migrations
COPY --from=duckdb-ext /opt/df/duckdb_extensions /opt/df/duckdb_extensions
COPY --from=web /build/web/dist /opt/df/web
COPY deploy/bin/ /opt/venv/bin/
RUN chmod 755 /opt/venv/bin/df-server /opt/venv/bin/df-worker /opt/venv/bin/df-admin && \
    chmod -R a-w /opt/df
USER 10001:10001
WORKDIR /opt/df/server
EXPOSE 8700
ENTRYPOINT ["tini","--"]
CMD ["df-server"]
