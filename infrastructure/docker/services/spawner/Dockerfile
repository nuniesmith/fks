# =============================================================================
# FKS Bot Spawner — Docker image
#
# Self-contained multi-stage build for the `spawner` binary.
# The spawner manages bot container lifecycles via the Docker socket.
#
# Build (from repo root):
#   docker compose build fks_bot_spawner
#
# The spawner requires /var/run/docker.sock mounted at runtime (see compose).
# It writes Prometheus SD config to /prometheus-sd/bots.json — mount a shared
# volume between spawner and prometheus containers.
# =============================================================================

# docker-compose.yml's `fks_bot_spawner` service points `dockerfile:` at THIS
# file (with `context: .` = repo root) and passes SERVICE_PORT / REPO_URL /
# REPO_REF as build args.
#
# Source acquisition mirrors the base/rust workspace builder: with REPO_URL
# empty (the default) the local build context is copied in; set SPAWNER_REPO /
# SPAWNER_REF in the environment to git-clone a specific ref instead.
# =============================================================================

ARG RUST_VERSION=1.94.1
ARG BUILDER_BASE=debian:bookworm-slim
ARG RUNTIME_BASE=debian:bookworm-slim

FROM ${BUILDER_BASE} AS base

ARG RUST_VERSION=1.94.1
ARG REPO_URL=""
ARG REPO_REF=main
# Cache-bust pin for the clone layer. A branch name like "main" is a moving
# target Docker's layer cache can't see through — with REPO_COMMIT unset, a
# rebuild can silently reuse a stale cached clone and ship old code while
# reporting success. run.sh resolves this to the remote head sha per build
# (resolve_build_pins); any change invalidates the clone layer.
ARG REPO_COMMIT=""

ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        curl ca-certificates pkg-config libssl-dev protobuf-compiler g++ make git \
    && rm -rf /var/lib/apt/lists/*

RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | \
    sh -s -- -y --no-modify-path --profile minimal \
              --default-toolchain ${RUST_VERSION} && \
    chmod -R a+w ${RUSTUP_HOME} ${CARGO_HOME}

WORKDIR /build

# ── Source acquisition: git clone OR bind-mount from local context ────────────
# ${REPO_COMMIT} participates in the RUN's cache key via the echo; when set it
# is also verified against the clone so a stale mirror fails loudly.
RUN --mount=type=bind,source=.,target=/ctx \
    echo "source pin: ${REPO_COMMIT:-unpinned}" && \
    if [ -n "${REPO_URL}" ]; then \
        git clone --depth=1 --branch "${REPO_REF}" "${REPO_URL}" /tmp/_repo && \
        if [ -n "${REPO_COMMIT}" ]; then \
            actual="$(git -C /tmp/_repo rev-parse HEAD)" && \
            if [ "${actual}" != "${REPO_COMMIT}" ]; then \
                echo "ERROR: cloned ${actual} but expected ${REPO_COMMIT}" >&2 && exit 1; \
            fi; \
        fi && \
        cp -r /tmp/_repo/. . && \
        rm -rf /tmp/_repo; \
    else \
        cp -r /ctx/. .; \
    fi

ENV SQLX_OFFLINE=true \
    CARGO_TARGET_DIR=/build/target

# The spawner is a self-contained crate with its own nested [workspace]
# (services/spawner/crates/spawner/Cargo.toml) — it is NOT a member of the
# fks root workspace (which only has src/proto). Building `--bin spawner`
# from /build therefore fails with "no bin target named `spawner` in
# default-run packages". Point cargo at the crate's own manifest;
# CARGO_TARGET_DIR pins the output to the /build/target/release/spawner
# path the runtime stage copies from.
# export-secret-env (2026-08-24): the bridge that lets a NON-bot service (e.g.
# rithmic-connector, a plain compose service with no spawner lifecycle) use a
# credential entered via the webui's exchange_secrets store. Same image, same
# trust boundary (SPAWNER_DATABASE_URL, SPAWNER_SECRETS_KEY) as the server
# binary — see fks-spawner crates/spawner/src/bin/export_secret_env.rs for why
# this has to run inside THIS container rather than as an HTTP route.
RUN cargo build --release --manifest-path services/spawner/crates/spawner/Cargo.toml \
        --bin spawner --bin export-secret-env && \
    strip /build/target/release/spawner /build/target/release/export-secret-env

# ── Runtime image ─────────────────────────────────────────────────────────────
FROM ${RUNTIME_BASE}

ARG APP_USER=appuser
ARG SERVICE_PORT=8090

RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates curl && \
    ( apt-get install -y --no-install-recommends libssl3 2>/dev/null || \
      apt-get install -y --no-install-recommends libssl3t64 ) && \
    rm -rf /var/lib/apt/lists/*

RUN useradd -u 1000 -m -s /bin/bash ${APP_USER}

WORKDIR /app

COPY --from=0 /build/target/release/spawner /app/spawner
COPY --from=0 /build/target/release/export-secret-env /app/export-secret-env

# Prometheus SD output directory (must be a shared volume with prometheus)
RUN mkdir -p /prometheus-sd && chown ${APP_USER}:${APP_USER} /prometheus-sd /app

USER ${APP_USER}

ENV RUST_LOG=info,spawner=debug \
    SPAWNER_HOST=0.0.0.0 \
    SPAWNER_PORT=${SERVICE_PORT} \
    ALLOWED_IMAGE_PREFIX=fks-bot- \
    MAX_CONCURRENT_BOTS=20 \
    ALLOWED_NETWORK=fks_network \
    PROMETHEUS_SD_PATH=/prometheus-sd/bots.json

EXPOSE ${SERVICE_PORT}

HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=10s \
    CMD curl -f http://localhost:${SPAWNER_PORT:-8090}/health || exit 1

CMD ["/app/spawner"]
