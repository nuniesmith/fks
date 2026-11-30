# fks

**FKS Trading System — infrastructure, orchestration, and runtime.**

The FKS monorepo: every component of the platform lives here, with full
history (subtree merges, 2026-11-29). It builds the Docker images, runs the
full container stack, and owns all CI/CD, monitoring config, and deployment
tooling. Production strategies, secrets, and live state stay **outside** it —
in the private `fks-state` repo and the encrypted snapshots managed by
[`docs/STATE_BACKUP.md`](docs/STATE_BACKUP.md). `fks-governance` and
`fks-tapes` also stay separate and private.

---

## The pieces

| Path | What |
|------|------|
| `crates/exchange-apiws` | Exchange REST/WS clients (also published to crates.io) |
| `crates/indicators-ta` | TA math + regime detection (imports as `indicators`; also on crates.io) |
| `crates/rustrade` | Trading framework (`Bot`, `Brain`, supervisor, risk, backtest) — nested workspace |
| `crates/rithmic-connector` | Read-only Rithmic futures market data — nested workspace |
| `services/janus` | Trading brain (strategies, signals, ML) — nested workspace. Advisory only. |
| `services/spawner` | Bot factory: spawner service, `crypto-bot-core` SDK, the bots (each its own workspace) |
| `bots/crypto` | The live Kraken regime bot (real money — read its `AGENTS.md` first) |
| `web/` | SvelteKit admin UI + iPhone PWA |
| `mobile/` | Kotlin Multiplatform app |
| `mcp/` | Python MCP server for the edge ladder |
| `src/proto`, `proto/` | `fks-proto` crate + protobuf source of truth |
| `src/sql/` | Postgres bootstrap baked into the image (`janus/`, `spawner/`) |
| `docker-compose*.yml`, `infrastructure/` | The ~20-service stack, Dockerfiles, nginx/prometheus/grafana config |
| `scripts/` + `run.sh` | Operational tooling (DB bootstrap, build, health, `fks-state.sh` backups, …) |

The root Cargo workspace holds only `src/proto`, `exchange-apiws` and
`indicators-ta`; the other Rust workspaces keep their own `Cargo.toml` +
`Cargo.lock` and depend on the in-tree crates **by path**, never crates.io.
`SPLIT_PLAN.md` and `docs/architecture/REPO_TOPOLOGY.md` describe the old
multi-repo split and are kept for history only.

The **private** `fks-state` sibling still holds the trading edges and the
`advisor`/`orb-briefing` services (compose profile `state`, built from a local
`../fks-state` checkout).

> The Python "Ruby" data/engine/trainer service was **removed** (2026-06-07) —
> janus is the platform now. See
> [`docs/architecture/RUST_MIGRATION.md`](docs/architecture/RUST_MIGRATION.md).

---

## Stack (containers)

Roughly 20 containers (the core ones):

| Service | Container | Port(s) | Role |
|---------|-----------|---------|------|
| Nginx | `fks_nginx` | 80 | Reverse proxy (TLS via Tailscale) |
| Janus | `fks_janus` | 7000/7001/8080/8180 | Native data ingestion + burn ML + brain REST/gRPC |
| WebUI | `fks_webui` | 3001 | SvelteKit frontend |
| Spawner | `fks_bot_spawner` | 8090 | Bot container lifecycle (Docker socket) |
| Postgres | `fks_postgres` | 5432 | Persistent storage (janus_db, fks_db=spawner) |
| Redis | `fks_redis` | 6379 | State, caching, pub/sub |
| QuestDB | `fks_questdb` | 9000/9009 | Time-series data |
| Qdrant | `fks_qdrant` | 6333/6334 | Vector embeddings (optional) |
| Prometheus | `fks_prometheus` | 9090 | Metrics collection (incl. `fks-bots` SD) |
| Grafana | `fks_grafana` | 3000 | Dashboards (served at `/grafana/`) |
| Alertmanager | `fks_alertmanager` | 9093 | Signal routing + Discord bridge |
| Loki + Promtail | — | 3100 | Log aggregation |
| Jaeger | `fks_jaeger` | 16686 | Distributed tracing (memory storage) |

Plus the dynamically-spawned `fks-bot-*` containers managed by the spawner
(placed on `fks_network` with `cap_drop: ALL`, scraped by Prometheus via the
file_sd config the spawner writes), and — behind the **`state`** compose
profile on hosts with the private `../fks-state` sibling checkout — the
`fks_advisor` (daily/weekly Discord digests) and `fks_orb_briefing` (pre-market
briefing + sized ORB day-plan) services. `run.sh` auto-enables the `state`
profile when `../fks-state` exists.

## Access

All access via **Tailscale HTTPS** — `https://<your-tailnet-host>.ts.net`.
No external ports. Nginx terminates TLS using Tailscale-issued certs.
No Authelia, no Let's Encrypt.

WebUI login: SHA-256 hashed password (`WEBUI_PASSWORD_HASH` in `.env`).
Internal services trust `X-Internal-Token` (set by nginx, validated by e.g.
the spawner).

## Getting started

```bash
# 1. Copy env template and fill in secrets
cp .env.example .env
# Edit .env — set XAI_API_KEY, KRAKEN_API_KEY, etc.

# 2. Generate remaining secrets
./run.sh generate-secrets

# 3. Pull and start everything
./run.sh all

# 4. Check health
./run.sh health
```

## run.sh commands

| Command | Description |
|---------|-------------|
| `./run.sh all` | Start full stack (build if needed, bootstrap DBs) |
| `./run.sh fresh` | Rebuild all images + restart (keeps volumes) |
| `./run.sh fresh --reset-volumes` | Full wipe + rebuild from scratch |
| `./run.sh fix-db` | Bootstrap/repair all Postgres databases |
| `./run.sh health` | Check all service health endpoints |
| `./run.sh build [service]` | Rebuild one or all images |
| `./run.sh restart [service]` | Restart one or all containers |
| `./run.sh logs [service]` | Tail container logs |
| `./run.sh generate-secrets` | Generate all required secrets |

## How builds work

Every image builds from this checkout with the **repo root as build context**,
so path dependencies on the in-tree crates resolve. Nested workspaces build
via `MANIFEST_PATH` (e.g. `services/janus/Cargo.toml`) in the generic
`infrastructure/docker/base/rust/Dockerfile`; the spawner, the bots and
`bots/crypto` have their own Dockerfiles that copy the crates they need in the
monorepo layout. The Rithmic connector is self-contained and builds with
`crates/rithmic-connector` as its context.

CI (`.github/workflows/publish-images.yml`) builds every image on a push to
`main`, pushes it to GHCR, and asks the oryx deploy to pull it.

---

## Repository layout

See [The pieces](#the-pieces) above. Bot images build from the repo root;
`./run.sh build-bots` builds the reference images, then spawn from the WebUI
`/bots`:

- `fks-bot-example` — the minimal template (heartbeat + `fks_bot_*` metrics).
- `crypto-demo` — a working bot exercising the whole stack (rustrade +
  indicators-ta + exchange-apiws), with an optional `JanusBrain` that
  delegates decisions to janus.

`services/spawner/bots/spot-portfolio` is the spot rebalancer (dry-run image
by default):
`docker build -f services/spawner/bots/spot-portfolio/Dockerfile -t fks-bot-crypto-spot:latest .`

---

## Where to go next

- The repo map + per-repo deep dives? → [`docs/architecture/PLATFORM_ARCHITECTURE.md`](docs/architecture/PLATFORM_ARCHITECTURE.md)
- Working on the framework? → [`nuniesmith/rustrade`](https://github.com/nuniesmith/rustrade)
- Working on the brain? → [`nuniesmith/janus`](https://github.com/nuniesmith/janus)
- Working on bot lifecycles? → the [`fks-spawner`](https://github.com/nuniesmith/fks-spawner) repo (`crates/spawner/CLAUDE.md` there)
- Finishing the Python→Rust port? → [`docs/architecture/RUST_MIGRATION.md`](docs/architecture/RUST_MIGRATION.md)
- Working on the frontend? → [`nuniesmith/fks-web`](https://github.com/nuniesmith/fks-web)
- Remaining split moves? → [`SPLIT_PLAN.md`](SPLIT_PLAN.md)
- AI-assistant rules for this repo? → [`CLAUDE.md`](CLAUDE.md)
- Current roadmap? → [`TODO.md`](TODO.md)
