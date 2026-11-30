# FKS — Claude Code Project Instructions

## What this repo is

**`fks` is the FKS monorepo**: every component of the trading platform lives
here, with full history (subtree merges, 2026-11-29), and it runs the
production stack (Docker, nginx, Prometheus, …) and the deployment scripts.
It is **public**: every secret, strategy and piece of live state lives outside
it, in the private `fks-state` layer + encrypted snapshots (see
[`docs/GO_PUBLIC.md`](docs/GO_PUBLIC.md) and
[`docs/STATE_BACKUP.md`](docs/STATE_BACKUP.md)).

**Stack:** Rust + SvelteKit + Kotlin + Docker. ~20 containers. (The Python
"Ruby" service was removed — janus is the platform now. See
[`docs/architecture/RUST_MIGRATION.md`](docs/architecture/RUST_MIGRATION.md).)

### Layout

| Path | What | Notes |
|------|------|-------|
| `crates/exchange-apiws` | exchange REST/WS clients | root workspace member; also published to crates.io |
| `crates/indicators-ta` | TA math (imports as `indicators`) | root workspace member; also published to crates.io |
| `crates/rustrade` | trading framework (`rustrade-framework`, imports as `rustrade`) | nested workspace; `rust-toolchain.toml` pins 1.94.1 |
| `crates/rithmic-connector` | read-only Rithmic futures feed | nested workspace; compose profile `rithmic` |
| `services/janus` | trading brain | nested workspace; **advisory only**, edge not proven |
| `services/spawner` | spawner service + `crypto-bot-core` SDK + bots (`spot-portfolio`, `crypto-demo`, `fks-bot-example`, `rustrade-exchange-apiws`, Python recorders/edge-search) | each crate its own workspace |
| `bots/crypto` | the **live Kraken regime bot** (real money) | read `bots/crypto/AGENTS.md` first |
| `web/` | SvelteKit UI | own `CLAUDE.md` |
| `mobile/` | Kotlin Multiplatform app | own `AGENTS.md` |
| `mcp/` | Python MCP server | own `AGENTS.md` |
| `src/proto/`, `proto/` | `fks-proto` crate + `.proto` sources | root workspace member |
| `src/sql/` | DB bootstrap baked into the postgres image (`janus/`, `spawner/`) | — |

The root `Cargo.toml` holds only `src/proto`, `exchange-apiws` and
`indicators-ta`. Every other Rust workspace keeps its own manifest + lockfile
and depends on the in-tree crates **by path**. `SPLIT_PLAN.md` and
`docs/architecture/REPO_TOPOLOGY.md` describe the old split — history only.

Still **separate and private**: `fks-state` (trading edges, `advisor` /
`orb-briefing` via the compose `state` profile, encrypted snapshots via
`scripts/fks-state.sh`), `fks-governance`, `fks-tapes`.

> **When working in any sub-directory, read its sub-CLAUDE first.** This root
> file covers cross-cutting concerns: how the pieces wire together at the
> Docker layer, top-level conventions, and the consumption direction.

---

## Service map

| Service | Source | Host port(s) | Notes |
|---------|--------|--------------|-------|
| **Janus** | `services/janus` | 7000 / 7001 / 8080 / 8180 | Rust trading brain + native data ingestion + burn ML. The platform. |
| **WebUI** | `web/` | 3001 | SvelteKit 5 dashboard. Includes `/bots` for spawner control. |
| **Spawner** | `services/spawner` | 8090 | Bot container lifecycle. Mounts `/var/run/docker.sock`, writes Prometheus SD. |
| **Postgres** | — | 5432 | `janus_db` + `fks_db` on one instance (`fks_db` = spawner schema; renamed from `ruby_db` 2026-07-21, env var `RUBY_DB` retained). |
| **Redis** | — | 6379 | Shared pub/sub, state, caching. |
| **QuestDB** | — | 9000 / 9009 / 8812 | Time-series market data. |
| **Qdrant** | — | 6333 / 6334 | Vector embeddings (optional). |
| **Nginx** | — | 80 | Reverse proxy (TLS via Tailscale). Sets `X-Internal-Token`. |
| **Prometheus** | — | 9090 | Metrics. Scrapes `fks-bots` via spawner's file_sd. |
| **Grafana** | — | 3000 | Served at `/grafana/`. |
| **Alertmanager** | — | 9093 | Alerts + Discord bridge. |
| **Loki + Promtail** | — | 3100 | Log aggregation. |
| **Jaeger** | — | 16686 | Distributed tracing UI (memory storage). |

All ports bind to `127.0.0.1` — only reachable via localhost or Tailscale.
Spawned `fks-bot-*` containers go on `fks_network` with `cap_drop: ALL`,
`no-new-privileges:true`, forced `fks.bot=true` + `fks.bot_id=<uuid>` +
`fks.mode=...` labels, and expose `:9091/metrics`.

---


## Build & run commands (top level)

```bash
# Whole stack
./run.sh all                # build + start everything
./run.sh fresh              # rebuild images + restart
./run.sh health             # check service /health endpoints
./run.sh logs <service>     # tail one service

# Rust: each workspace builds from its own directory (see .github/workflows/rust.yml)
cargo check --workspace                                  # root: proto + exchange-apiws + indicators-ta
(cd services/janus && cargo test --workspace --lib)
(cd services/spawner/crates/spawner && cargo test)
(cd crates/rustrade && cargo test --workspace --all-features)
(cd web && npm run check && npm run test:unit && npm run build)
```

> Every image builds from this checkout with the repo root as context, so
> path deps resolve. There are no `*_REPO` / `*_REF` clone settings anymore.

### Docker compose profiles

| Profile | Adds |
|---------|------|
| `demo` | `crypto-demo` paper bot driving the janus brain end-to-end (image builds from `services/spawner/bots/crypto-demo`) |
| `state` | `advisor` + `orb-briefing` (Discord digests/briefings) — build from the **private** sibling `../fks-state`; `run.sh` auto-enables this profile when that checkout exists |
| `rithmic` | `rithmic-connector` (read-only futures feed, `crates/rithmic-connector`) — additionally runtime-gated on `RITHMIC_ENABLED=true` |
| `qdrant` | Qdrant vector database (now always-on; profile is legacy) |

### Cleanup commands

Neither `./run.sh clean` nor `./run.sh force-clean` can remove a
spawner-managed bot (`fks-bot-*`, `label=fks.bot=true`) — both explicitly
exclude/spare them, spared/left-running containers are reported, not silently
dropped. Stopping a money bot is the spawner's job, via
`POST /container/{id}/stop`, never these commands. `./run.sh network-cleanup`
also leaves `fks-bot-*` untouched, but it DOES stop every other stack
service including `fks_janus` — it prompts `[y/N]` before doing so.

---

## Architecture principles

### CRITICAL: no autonomous execution

The system is a **manual trading co-pilot**. All signal flow terminates at a
human decision point. The execution gate requires explicit operator
confirmation before any order. `EXECUTION_MODE=paper_trading` is the default —
never flip to `live` without full understanding. (The gate is being ported to
Rust inside janus — see RUST_MIGRATION.md §6 Phase 3 — with exhaustive parity
tests; the invariant holds throughout.)

```
Janus (signal) → execution gate → Human confirmation → Broker API
```

### Data flow

**Janus is the source of truth** for market data: it ingests natively over
`exchange-apiws` / exchange WebSockets (`DATA_SOURCE`/`DATA_EXCHANGE`/`DATA_WS_URL`)
and writes QuestDB/Postgres/Redis directly. The old Python data service was
removed; don't add a second data path elsewhere.

### Security

- All access via Tailscale HTTPS. No external ports.
- Nginx terminates TLS with Tailscale certs (`infrastructure/certs/`, gitignored).
- Internal services trust `X-Internal-Token` (set by nginx on every proxied request, validated by the spawner; other services will follow).
- All containers run with `no-new-privileges:true` and `cap_drop: ALL`.
- Secrets in `.env` only — never hardcoded, never committed.

### Databases

| DB | Schema location | Used by |
|--|--|--|
| `janus_db` (Postgres) | janus repo `sql/` + `src/sql/janus/` bootstrap | Janus services |
| `fks_db` (Postgres) | `src/sql/spawner/` (`002`–`011`: `bot_runs`/`bot_configs`, secrets, notifications, `ui_layouts`, `net_worth_snapshots`, treasury, edge factory, the scoped `fks_backtest` role, webui auth + `webui_alert_acks`) | Spawner (renamed from `ruby_db` 2026-07-21; env var `RUBY_DB` retained) |
| QuestDB | — | Tick / bar storage |
| Qdrant | — | Vector embeddings (optional) |

### Observability

- **Metrics:** Prometheus scrapes spawner self-metrics + dynamic `fks-bots` via file_sd.
- **Logs:** All containers log JSON to stdout; Promtail ships to Loki; view in Grafana.
- **Tracing:** Jaeger (memory storage; not durable).
- **Alerting:** Alertmanager → Discord bridge.

---

## Cross-cutting code conventions

### Depending on the in-tree crates

Rust code here depends on the framework, TA and exchange crates **by path**,
never from crates.io (so a change to a crate is tested against its consumers
in the same PR):

```toml
rustrade       = { package = "rustrade-framework", path = "<rel>/crates/rustrade/crates/rustrade" }
indicators-ta  = { path = "<rel>/crates/indicators-ta" }      # import as `indicators`
exchange-apiws = { path = "<rel>/crates/exchange-apiws", default-features = false, features = [...] }
```

A Dockerfile that builds such a crate must copy those crates in the same
relative layout (see `services/spawner/bots/crypto-demo/Dockerfile`).

### Rust

- **Edition 2024**, minimum `rust-version = "1.94.1"`.
- **Error handling:** `anyhow` in binaries, `thiserror` in libraries.
- **Async:** Tokio. Each crate picks the minimum features it needs.
- **Lints:** clippy + `unsafe_code = "warn"`. Fix warnings before committing.

### SvelteKit (WebUI)

- **Svelte 5 runes only** (`$state`, `$derived`, `$effect`, `$props`, `$snippet`).
- **No `slot="..."`** — use snippets.
- **`api` from `$lib/api/client.ts` is an object**, not a callable. `api.get(url)`, `api.post(url, body)`, …
- **Adapter:** `@sveltejs/adapter-node`. Dev on 5173, prod container on 3000 (mapped to host 3001).
- **WebUI M0–M3 buildout (landed 2026-07, in `nuniesmith/fks-web`):** installable
  iPhone PWA (manifest/icons/iOS meta/safe-areas); RBAC at the `routeRequest` seam
  (viewer < operator < admin — kill = operator+, rearm/keys/notifications/risk =
  admin-only); cockpit live-status (three-state `/status` live-twin feed +
  mode-mismatch guard) + alert-ack inbox (`webui_alert_acks`, sha256(labels+activeAt)
  identity); Money-snapshot landing panel. Auth Phase 1 (scrypt + DB sessions,
  scoped `fks_webui` role) is live. SQL for auth + acks: `010_webui_auth.sql`,
  `011_webui_alert_acks.sql`.

### Protocol Buffers

- All `.proto` files in `proto/fks/`.
- Package naming: `fks.<service>.v1` (e.g. `fks.signals.v1`, `fks.execution.v1`).
- `src/proto/` is the `fks-proto` Rust crate that compiles the protos.
- Regenerate with `./scripts/gen-proto.sh`. `buf` is the linter.

---

## Common workflows

### Adding a new bot/strategy

Create a crate under `services/spawner/bots/` (or, for private edges, under
`fks-state`'s `bots/`) with its own `[workspace]`, depending on the in-tree
`rustrade` + `indicators-ta` + `exchange-apiws` by path. Implement a
`rustrade::Brain`. Ship it as an `fks-bot-*` Docker image the spawner can
launch. `services/spawner/bots/fks-bot-example/` is the working reference.

### Adding a new service to the stack

1. Decide where it lives in this tree (or, for private code, `fks-state`).
2. Add the Dockerfile to `infrastructure/docker/services/<name>/` (or reuse a
   base image from `infrastructure/docker/base/`; nested Cargo workspaces use
   its `MANIFEST_PATH` arg).
3. Add the compose entry with the standard security defaults
   (`security_opt: no-new-privileges:true`, `cap_drop: ALL`,
   `restart: unless-stopped`, healthcheck, logging).
4. Bind the host port to `127.0.0.1` only.
5. If it needs scraping, add a Prometheus scrape config.
6. If it needs to be reachable via the WebUI, add an nginx location block.

### Regenerating proto stubs

```bash
./scripts/gen-proto.sh
```

---

## Gotchas

- **Nested workspaces.** `cargo` from the repo root only sees the root
  workspace; run checks from the workspace's own directory. Don't flatten
  them into the root without a reason — their lockfiles are deliberate.
- **Janus is advisory.** Its execution path is not qualified for live money
  (see `services/janus/AGENTS.md`).
- **External volumes** are declared `external: true` in `docker-compose.yml`
  (`prometheus_data`, `grafana_data`, `alertmanager_data`). Create them once:
  ```bash
  docker volume create prometheus_data
  docker volume create grafana_data
  docker volume create alertmanager_data
  ```
- **Model files** are gitignored (`.onnx`, `.pt`, `.safetensors`). Only
  champion model metadata + feature contracts are tracked. Binaries live in
  `models/` and get mounted into janus.
- **Tailscale certs** under `infrastructure/certs/` are gitignored. Generate
  with `scripts/generate-certs.sh` after `tailscale serve` is set up.

---

## Where to dig deeper

- **The platform map (canonical):** [`docs/architecture/PLATFORM_ARCHITECTURE.md`](docs/architecture/PLATFORM_ARCHITECTURE.md) — all nine repos, per-repo deep dives, contracts (bot/signal/secrets/observability paths), ports, security model, integration status.
- **The repo map (historical):** [`docs/architecture/REPO_TOPOLOGY.md`](docs/architecture/REPO_TOPOLOGY.md) — superseded by the above.
- **Old split plan (superseded by the monorepo):** [`SPLIT_PLAN.md`](SPLIT_PLAN.md).
- **The cross-cutting roadmap:** [`TODO.md`](TODO.md).
- **Per-sub-codebase CLAUDE.md files** — read these *first* when working in that directory.
