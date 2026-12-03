# FKS continuity — Phase 1 plan: shadow-recorder MVP

Implementation plan for the report's Phase 1 (thin shadow recorder + bounded
ring buffer + chunk metadata + behavioural health endpoint on a cloud VPS),
adapted to the audited reality of 2026-12-02
([AUDIT-2026-12-02.md](AUDIT-2026-12-02.md)). Operator decisions are listed at the end;
decision 1 (VPS provider/region) was made by the operator on 2026-12-02,
the rest remain open.

## What the audit changes about the report's Phase 1

1. **The recorder already exists.** `fks-bot-recorder`
   (`services/spawner/bots/recorder/`) is keyless, append-only, gzip-per-day,
   has a gap ledger, per-connection stall detection/recycling, and a
   behavioural `:9091` contract (`/health`, `/status`, `/metrics`). Phase 1 is
   **not** "build a recorder" — it is "package the existing recorder for a
   second host and give it chunked, shippable output".
2. **QuestDB dedup work mostly evaporates.** The report's Phase 2 `DEDUP SKIP
   KEYS` precondition is already satisfied on the only QuestDB market table
   (`candles_crypto`, keys `symbol, exchange, interval, timestamp`). Tick
   streams live in the lake, not QuestDB, so "ship to QuestDB" becomes "ship
   chunks into the lake (+ optional kline backfill into `candles_crypto`,
   whose dedup will collapse overlaps for free)".
3. **Ring sizing uses measured numbers.** Current profile ≈ 1.28 GB/day
   compressed (mean of 14 days, range 0.59–2.10). A 40 GB VPS disk with a
   ~27 GB safe ring holds ≈ 20 days of the current profile — ample for the
   report's intended outage windows, but the report's "93 days" figure came
   from a lighter model than what actually runs today.
4. **Observed gaps are minutes, not seconds.** A 7.7-minute recorder stall
   (2026-12-01) and ~41 min cumulative disconnect gaps on one recorder since
   2026-10-21 were already survived on oryx with no data loss *because the
   oryx recorder kept running*. The VPS node exists for the case where oryx
   itself is down; the drill must therefore stop oryx's *recorders*, which
   the audit confirms are safe to stop (spawner-managed, `mode=record`, no
   trading role, distinct from `fks-bot-crypto-regime` and its
   `kraken:spot:default` lease).

## Deviation from the report, and why

- **Chunk format: zstd-compressed JSONL, not Parquet.** The lake's existing
  format is `jsonl.gz` per day; keeping chunk files in the same envelope
  (`{"recv_ts_ms", "stream", "data"}`) means the oryx-side importer is a file
  move + integrity check with zero new parsing code, and existing tooling
  (edge search, gap auditor) reads chunks unchanged. Parquet conversion is a
  later optimization, if ever needed; it is not load-bearing for the
  continuity property.
- **Recorder reuse over rewrite.** Same image (`ghcr.io/nuniesmith/
  fks-bot-recorder`) on both hosts, different profile env. One codebase, one
  fix path, identical semantics for gap ledgers (which makes cross-host gap
  reconciliation trivial).

## Build order

### Step 1 — Chunked write mode in the recorder (`fks-spawner`/monorepo `services/spawner/bots/recorder/`)

- New module alongside the existing day-rotating writer: when
  `RECORDER_CHUNK_SECONDS` is set (default 0 = today's behaviour), the writer
  closes an immutable chunk every N seconds (target 300 s) and emits
  `.meta.json` beside it:
  `{stream, symbol, exchange_ts_min/max, recv_ts_min/max, row_count, sha256,
  gap_seconds_in_chunk}`. Write to `.tmp`, fsync, atomic rename — the report's
  protocol, unchanged.
- Ring layout under `DATA_DIR` (on the VPS: `/var/lib/fks-ring/`):
  `<SYMBOL>/<stream>/<YYYY-MM-DD>/<HHMM>.jsonl.gz` + `.meta.json`, plus
  `_gaps/` and `_state/` exactly as today.
- Pruner in the same process (it already owns the data dir): purge chunks
  acked/shipped > 2 h; at 85 % disk purge all shipped; at 90 % shed oldest
  unshipped L2 chunks first. Watermarks configurable; defaults from the report.
- Tests: chunk rotation under injected clock, meta contents, pruner
  watermarks, no impact on chunk-less mode (existing tests keep passing).

### Step 2 — `/healthz` behavioural endpoint

Extend the existing `:9091` server (new route so the docker healthcheck's
`/health` semantics stay stable):

- 200 only if: every subscribed stream's last message age is within its SLA
  (< 15 s for bookTicker/markPrice, < 90 s for klines-type polls; `forceOrder`
  judged by `connected` + freshness of the *group*, since silence is legal),
  all connection groups report `connected`, disk used < 85 %, and ring
  headroom > 10 %.
- Body includes: outage-accumulated `unshipped_chunks`, oldest unshipped
  chunk age, ring utilization %, gap totals. This is exactly the "surface
  outage duration + queued segment count" behaviour the report asks for, and
  it doubles as the Continuity Status page's data source later.

### Step 3 — VPS provisioning + deploy path

- Provision (**DECIDED 2026-12-02: Linode Nanode, Toronto, $5/mo,
  1 vCPU / 1 GB RAM / 25 GB — same account and shape as princess**). One hard
  gate follows from the region choice: Toronto is a datacenter IP in a
  geo-block-sensitive jurisdiction, and the oryx side has a geo-blocking
  history with Binance REST (`RECORDER_BACKFILL_OI` exists for exactly that
  reason). Before Phase 1 is called done, run a 24 h public-websocket soak
  from the VPS against every recorded venue/stream; if any stream is refused
  or silently dropped, the fallback is an EU region (FR/DE) with the rest of
  this plan unchanged.
- Bootstrap (documented in `fks-state`, **not** in this public repo): ufw
  deny-all + SSH over Tailscale only, chronyd with the same hardened config as
  oryx, Docker, then a small compose file running the public `fks-bot-recorder`
  image with the VPS profile env — no spawner on the VPS (the image allowlist
  is a spawner-side control; the VPS runs plain Docker, which is fine because
  nothing secret or privileged runs there).
- The bot definitions themselves already follow the repo's pipeline: recorder
  changes land via the existing CI (recorder.yml publishes
  `ghcr.io/nuniesmith/fks-bot-recorder`), and oryx-side instance config goes
  through spawner templates / `bots/*.yaml` + botsync as today. The VPS
  compose references the same published tag, so one image serves both hosts.

### Step 4 — Wire-up on oryx (readiness + visibility, minimal for Phase 1)

- Prometheus: scrape the VPS `:9091/metrics` (and `/healthz`) over Tailscale;
  alert on `fks_recorder_up == 0`, `last_message_age_seconds` beyond SLA, ring
  utilization > 85 %, clock offset > 50 ms (chronyd metrics). Reuses the
  existing `fks-bots` pattern; the spawner's file_sd is not involved on the
  VPS side, so this is a static scrape job.
- The full ship/ack/merge path is the report's Phase 2 and is deliberately
  out of scope here; Phase 1's exit criterion is a self-sufficient ring that
  survives an oryx outage and reports honestly about it.

### Step 5 — The drill (what "proven" means)

Planned, announced drill, ~20 min, touching only recorders:

1. Stop the four oryx stream recorders through the spawner API
   (`POST /container/{id}/stop`) — recorders only; **the live bot is not
   touched**.
2. Confirm the VPS `/healthz` goes on recording; note ring growth and
   unshipped-chunk reporting.
3. Also stop oryx's QuestDB container for part of the window to observe the
   no-dependency property of the ring (optional but cheap).
4. Restart oryx recorders. Compare, per stream and symbol: VPS ring chunk
   coverage vs oryx lake day files vs `_gaps/` ledgers on both hosts.
   **Pass** = zero 1-minute kline buckets missing, zero data gaps in the VPS
   ring during the window (the oryx gap ledger will show the planned outage;
   the VPS one must not), healthz verdicts flipped to degraded during the
   window and back.

## Components and files

| Change | Where | Kind |
|---|---|---|
| Chunk writer + `.meta.json` + ring layout + pruner | `services/spawner/bots/recorder/recorder/` (new module + `config.py` settings) | code |
| `/healthz` route + SLA verdicts | `services/spawner/bots/recorder/recorder/server.py` | code |
| Tests for all of the above | `services/spawner/bots/recorder/tests/` | code |
| Recorder template variant for the VPS profile (symbols/streams per chosen profile) | fks-spawner template registry (as on oryx today) | config |
| VPS bootstrap + compose (secrets-free, private) | `fks-state` | config |
| Prometheus scrape job + alerts for the VPS node | `infrastructure/config/prometheus/prometheus.yml` | config |
| Drill runbook | `docs/continuity/` | doc |

Effort estimate: the report's 8–12 h for Phase 1 is realistic here and
probably low, because Steps 1–2 are additions to a tested, working recorder
rather than a from-scratch build; budget a full weekend with the drill.

## Ring sizing with measured numbers

| Profile (for the open question) | Basis | GB/day (measured/model) | 27 GB safe ring runway |
|---|---|---|---|
| "Today's profile" — 3 symbols bookTicker + forceOrder + markPrice@1s + market-wide liquidations + REST snapshots | measured | ≈ 1.3 (0.6–2.1) | ≈ 20 days |
| Report Profile A (trades, 1m klines, 1m funding/OI, 1 Hz L2 snapshots) | model, unverified | 0.30 | ≈ 90 days |
| Report Profile B (100 ms L2 deltas) | model, unverified | 1.15 | ≈ 23 days |

If Profile A is chosen, it is a *reduction* from what oryx records today;
the VPS profile env would drop `bookTicker` to a 1 Hz snapshot mode or subset
symbols — that is a real product decision, not an implementation detail.

With the decided Nanode (25 GB disk), the usable ring is ~19.5 GB before the
85% watermark — scale the table's runway column by ~0.7 (≈14 days at today's
profile, ≈60+ days under Profile A).

## Open questions — operator decisions

1. **VPS provider and region — DECIDED (operator, 2026-12-02): Linode
   Nanode, Toronto, $5/mo (1 vCPU / 1 GB RAM / 25 GB), same account and shape
   as princess.** Consequences: the 25 GB disk leaves a ~19.5 GB usable ring
   (~15 days at today's measured ≈1.3 GB/day; longer under a reduced
   profile); 1 vCPU is tight at today's full profile (see decision 2); and
   the Toronto datacenter IP carries the geo-blocking risk the EU
   recommendation guarded against — the 24 h public-websocket soak in the
   build steps is the hard gate, with an EU region as the fallback if any
   stream is refused.
2. **Recording profile.** Today's profile (≈ 1.3 GB/day, ≈ 20-day ring) vs the
   report's lighter Profile A (≈ 0.3 GB/day claimed, ≈ 90-day ring) vs heavier
   Profile B. Choice sets RAM/CPU sizing too (btc recorder uses ~44 % of a
   vCore today; a 2-vCore VPS is comfortable, 1 vCore is not, at today's
   profile).
3. **CME/Rithmic stays oryx-only** — the report assumes it; nothing in the
   audit contradicts it (rithmic-connector isn't even running today), but it
   should be an explicit operator confirmation, not an assumption.
4. **Princess topology and the Continuity Status page** (report §3) — deferred
   to the plan's Phase 2 discussion; no decision owed for Phase 1 itself.
