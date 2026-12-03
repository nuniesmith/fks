# fks-bot-recorder

Records raw public market data, append-only: a venue's websocket streams and
REST snapshots, one file per symbol, stream and UTC day, with a **gap ledger**
so missing data is never mistaken for a quiet market. The spawner runs one
container per recorder instance, configured from a template's form; nothing
here needs a key.

Ported from the `btc` repo's recorder, which has recorded BTCUSDT on oryx since
2026-10-21, and generalized (EDGE_FACTORY_PLAN §5). Python on purpose: the
dataset matters more than the language, and this code is proven against the
two Binance traps below.

## Settings (environment)

| Variable | Default | Meaning |
|---|---|---|
| `RECORDER_SYMBOLS` | required unless market-wide streams are set | comma-separated, e.g. `BTCUSDT,ETHUSDT` |
| `RECORDER_VENUE` | `binance-usdm` | the only venue so far |
| `RECORDER_STREAMS` | all three (none without symbols) | `forceOrder` (liquidations), `bookTicker` (best bid/ask), `markPrice@1s` (mark, index, funding) |
| `RECORDER_MARKET_STREAMS` | none | one feed for every symbol: `forceOrder@arr` (every liquidation on the exchange, ~0.7 msg/s, a few MB a day) or `markPrice@arr` (every symbol's mark price and funding, ~229 symbols a message) |
| `RECORDER_REST` | both (none without symbols) | `openInterest`, `premiumIndex` |
| `RECORDER_REST_SECONDS` | `300` | between REST snapshots, at least 60 |
| `RECORDER_BACKFILL_OI` | `0` | `1` also backfills open interest from Binance Vision daily metrics, as the btc recorder did while its REST access was geo-blocked |
| `RECORDER_CHUNK_SECONDS` | `0` | `0` keeps the day-file layout below; `N` ≥ 60 switches to **chunked mode**: an immutable gzip chunk closed every `N` seconds (the continuity plan targets 300), each with a `.meta.json`, plus the pruner |
| `RECORDER_CHUNK_ACK_RETENTION_SECONDS` | `7200` | chunked mode: purge a shipped chunk this long after its `.ack` appeared (the plan's 2 h) |
| `RECORDER_CHUNK_SHIP_DISK_PCT` | `85` | chunked mode: data-dir filesystem percent used at which every shipped chunk is purged at once |
| `RECORDER_CHUNK_SHED_DISK_PCT` | `90` | chunked mode: percent used at which the oldest *unshipped* chunks are shed as well, until back under |
| `RECORDER_CHUNK_SHED_ORDER` | `bookTicker,markPrice,forceOrder,snapshots` | chunked mode: which streams' unshipped chunks shed first (stream folder names; unlisted streams go last) |
| `DATA_DIR` | `/data` | where the files go |
| `RECORDER_PORT` | `9091` | `/health`, `/metrics`, `/status` |
| `FKS_BOT_ID` | `local` | set by the spawner |
| `HTTPS_PROXY` | unset | optional egress proxy |

A setting the recorder can't use stops it at startup with a message saying
which one, before it opens a connection.

## Files, under `DATA_DIR`

| Path | Holds |
|---|---|
| `<SYMBOL>/<stream>/YYYY-MM-DD.jsonl` | `{"recv_ts_ms", "stream", "data"}` per message: the raw frame plus our receive time. Gzipped once the UTC day closes, never edited after. `markPrice@1s` goes in `markPrice/`. |
| `<SYMBOL>/snapshots/YYYY-MM-DD.jsonl` | REST snapshots, same envelope, `"stream": "rest:snapshots"` |
| `ALL/<stream>/YYYY-MM-DD.jsonl` | market-wide streams, same envelope (`"stream": "!forceOrder@arr"`) |
| `_gaps/YYYY-MM-DD.jsonl` | `{"group", "start_ms", "end_ms", "reason"}`, one line per stretch a connection recorded nothing |
| `_state/status.json` | the heartbeat `/status` serves |

The btc recorder's layout is the same minus the `<SYMBOL>/` level, so its
history copies in by moving `forceOrder/`, `bookTicker/`, `markPrice/` and
`snapshots/` under `BTCUSDT/`.

### Chunked mode (`RECORDER_CHUNK_SECONDS`)

Instead of an open day file per stream, each stream writes immutable chunks:

| Path | Holds |
|---|---|
| `<SYMBOL>/<stream>/<YYYY-MM-DD>/<HHMM>.jsonl.gz` | the chunk's lines, same gzip compression and `{"recv_ts_ms", "stream", "data"}` envelope as the day layout — a later stage can splice them into the lake with no re-parsing |
| `<…>/<HHMM>.jsonl.gz.meta.json` | `{stream, symbol, exchange_ts_min/max, recv_ts_min/max, row_count, sha256, gap_seconds_in_chunk}` written when the chunk closes; `sha256` is the digest of the chunk file's bytes, `exchange_ts_*` is the venue's own event time (`E`, or `time`) or null when the payload has none, and `gap_seconds_in_chunk` is the stream's connection-group gap ledger time overlapping the window, best-effort at close time (the `_gaps/` ledger stays the authoritative record) |
| `<…>/<HHMM>.jsonl.gz.ack` | written by the later **ship stage** (never by the recorder) once the chunk has landed in the lake; its presence is the whole shipped state — there is no database or state file |

`<HHMM>` is the chunk's start in UTC, aligned to whole `RECORDER_CHUNK_SECONDS`
since the epoch, so windows never overlap; if a previous run already closed the
chunk a restart's window lands on, the new file gets a `-1`, `-2`, … suffix
rather than overwriting an immutable chunk. Every chunk is written to a `.tmp`
file, fsynced, then atomically renamed — a partial chunk is never visible under
its final name. A window in which nothing arrived still closes as an empty
chunk (`row_count: 0`), so the ring's coverage stays contiguous; windows before
the first message or during downtime are not invented (the gap ledger owns
those). The OI backfill keeps writing its historical day files in either mode.

While recording, the same process also prunes the ring:

1. a shipped chunk is purged (chunk + `.meta.json` + `.ack`) once its `.ack` is
   older than `RECORDER_CHUNK_ACK_RETENTION_SECONDS`;
2. at `RECORDER_CHUNK_SHIP_DISK_PCT` percent used on the data dir's
   filesystem, every shipped chunk is purged immediately;
3. at `RECORDER_CHUNK_SHED_DISK_PCT`, the oldest unshipped chunks are shed as
   well — `RECORDER_CHUNK_SHED_ORDER` streams first (bookTicker, the L2
   firehose, before the slower and historical streams) — until back under the
   watermark or nothing unshipped is left.

`_gaps/` and `_state/` behave identically in both modes.

### The gap ledger

A gap is time a **connection** recorded nothing, by reason:

| Reason | From | To |
|---|---|---|
| `startup` | the process start | the connection's first connect |
| `recorder_down` | the previous run's last heartbeat (written at least every 10 s, and on a clean stop) | the first connect |
| `disconnect` | the disconnect | the reconnect |
| `stall` | the connection's last message, when none of its streams has said anything for 5 minutes and it is recycled | the reconnect |

One quiet stream is never a gap: `forceOrder` prints only when liquidations
happen and can be silent for hours. Its silence is logged (after 10 minutes,
then hourly) and visible in `/status`.

## Continuity: shipping chunks to the lake

The operator's direction: **the VPS ring is a buffer, oryx's lake is the
archive** — "sync back to oryx and keep the node lean". Two tools ship the
chunks across and merge them into the lake; both are inert until invoked and
run *outside* the recorder process (`python -m recorder.shipper` on the VPS
beside the recorder, `python -m recorder.importer` on oryx beside the lake).
Neither is wired into any compose file yet — that is deploy-time work (the
VPS bootstrap and compose live in `fks-state`), noted again at the end.

The protocol, in one line: the shipper uploads closed chunks to a staging
dir on oryx; the importer validates each against its meta, merges it into
the lake day file, and writes a `<name>.ack` back into staging; the
shipper's next pass collects that ack and touches the local `<chunk>.ack`,
which hands the chunk to the Stage 1 pruner for retention. Nobody deletes a
local chunk but the pruner, and nothing is acked that is not in the lake.

### `recorder.shipper` (on the VPS)

| Variable | Default | Meaning |
|---|---|---|
| `SHIP_TARGET` | required | `[user@]host` the chunks ship to (rsync over ssh) |
| `SHIP_SSH_KEY` | unset | private-key path, passed to `ssh -i`; a path only, never key material |
| `SHIP_STAGING_DIR` | `/srv/fks-staging` | the staging dir on the target host |
| `SHIP_MIN_AGE_SECONDS` | `60` | select chunks closed at least this long ago (by mtime) |
| `SHIP_INTERVAL_SECONDS` | `300` | loop cadence (`--loop`) |
| `SHIP_COMMAND_TIMEOUT_SECONDS` | `120` | per-command timeout; an unreachable oryx must not hang the pass |
| `DATA_DIR` | `/data` | the ring, as the recorder uses it |

One pass: select unshipped chunks old enough and holding their
`.meta.json`; rsync each chunk + meta to the staging dir under the flat
staged name below; then list the staging dir for acks — each ack found is
touched onto its local chunk and removed from staging. A failed upload or
an unreachable oryx is a normal condition (the node buffers): it is logged,
the pass ends, and the next pass retries everything still unshipped. One
pass:

```bash
python -m recorder.shipper        # exit 0 on a clean pass, 1 if anything failed (cron-alertable)
python -m recorder.shipper --loop # a pass every SHIP_INTERVAL_SECONDS, exit code always 0
```

### `recorder.importer` (on oryx)

| Variable | Default | Meaning |
|---|---|---|
| `IMPORT_STAGING_DIR` | `/srv/fks-staging` | the staging dir to watch |
| `IMPORT_LAKE_DIR` | required | the lake tree holding `<SYMBOL>/<stream>/…` (e.g. `/srv/fks-lake/raw/binance/usdm/btc`); one importer per recorder instance's tree, mirroring the ring that ships to it |
| `IMPORT_MIN_AGE_SECONDS` | `30` | skip a pair whose newest file is younger — the upload may still be in flight |
| `IMPORT_INTERVAL_SECONDS` | `60` | loop cadence (`--loop`) |

One pass, per staged chunk + meta pair: skip it while too young; validate
the chunk bytes' sha256 and line count against the meta — on a mismatch the
pair moves to `<staging>/quarantine/` with an error logged and **no ack**;
otherwise merge it into the lake day file
`<lake_dir>/<SYMBOL>/<stream>/<day>.jsonl[.gz]` — exactly the day writer's
layout, existing lines + chunk lines stable-sorted by `recv_ts_ms` with
byte-identical duplicates collapsed — written to a temp file, fsynced, and
atomically renamed, so a reader never sees a half-merged day file; only
then write the empty `<name>.ack` into staging and delete the staged
copies. Re-importing the same chunk is safe: the merge runs again, the
verbatim duplicates collapse, and the ack is rewritten.

The dedup limit, honestly: an event dual-recorded by both hosts carries two
different `recv_ts_ms` values (each host's receive clock), so both lines
survive the merge — this stage measures and logs the verbatim overlap, and
the `_gaps/` ledgers on both hosts remain the reconciliation record.

### Staging layout

The staging dir is flat; each staged name encodes its ring path
(`<SYMBOL>/<stream>/<day>/<HHMM>.jsonl.gz`), so no directory tree is
recreated over ssh:

```
/srv/fks-staging/
  BTCUSDT__bookTicker__2026-12-03__1200.jsonl.gz        a staged chunk
  BTCUSDT__bookTicker__2026-12-03__1200.jsonl.gz.meta.json
  BTCUSDT__bookTicker__2026-12-03__1200.jsonl.gz.ack    "this one is in the lake"
  BTCUSDT__markPrice__2026-12-03__1205.jsonl.gz …
  quarantine/                                           pairs that failed validation
```

### Deploy-time wiring (not done here)

- VPS: the recorder (chunked mode) plus `python -m recorder.shipper --loop`
  as a second small service — same image, a different command; the compose
  snippet and the ssh key provisioning belong to `fks-state`, which is
  where the VPS bootstrap lives.
- oryx: `python -m recorder.importer --loop`, one per lake tree, alongside
  the running recorders; staging under `/srv/fks-staging`.
- The ack → pruner chain means the ring self-cleans once the pipeline is
  flowing; `/healthz`'s `unshipped_chunks` and the shipper's pass logs are
  the backlog's visibility until then.

## Auditing the lake: `recorder.gap_audit`

**Trust the data, not the ledger.** The `_gaps/` ledger admits the outages
the recorder's own connections noticed; the gap auditor is the independent
checker — it scans what actually landed in the lake and reconciles the two.
A hole the data shows that no ledger entry covers is data lost without the
recorder ever knowing; that is the tool's whole point. One-shot, strictly
read-only against the lake's data files: its only write is its own output
ledger.

```bash
python -m recorder.gap_audit --lake-dir /srv/fks-lake/raw/binance/usdm/btc
```

| Setting (env, CLI flag of the same name) | Default | Meaning |
|---|---|---|
| `GAP_AUDIT_LAKE_DIR` | required | the lake tree to audit, holding `<SYMBOL>/<stream>/` — a recorder instance's `DATA_DIR`, the importer's `IMPORT_LAKE_DIR` |
| `GAP_AUDIT_OUTPUT` | `<lake_dir>/_quality/data_quality_gaps.jsonl` | where the hole records go (point it outside the lake to keep the tree untouched entirely; `_quality/` is the one directory it may create) |
| `GAP_AUDIT_HF_THRESHOLD_SECONDS` | `60` | high-frequency hole threshold |
| `GAP_AUDIT_SNAPSHOT_CADENCE_SECONDS` | `300` | the snapshots stream's expected cadence (the recorder's REST default); holes beyond twice this |

How each stream's holes are found: **kline-type** streams (a `kline…`
folder, or a candle-shaped payload) get their present buckets reconstructed
from the payloads' own timestamps (`data.k.t`), bucketed at the candle's own
interval from `data.k.i` (1 minute by default); each maximal run of missing
buckets between two present ones is a hole. **High-frequency** streams
(bookTicker, markPrice, trades — everything else) get every stretch between
consecutive `recv_ts_ms` values beyond the threshold reported. The
**snapshots** stream is polled: intervals beyond twice the cadence are
holes. **`forceOrder` is not scanned at all** — a quiet market is legal
silence (the recorder itself never counts it as a gap), so its quiet spells
must not become holes. An unclassified stream type is treated as
high-frequency, and the pass log says how every stream was treated.

A hole overlapping any `_gaps/` ledger entry (the entry can live in the
adjacent days' files — an outage may span midnight) is `explained: true`;
one nothing covers is `explained: false`. Ledger entries covering no hole
are counted as ledger noise, never recorded. One honest limit: the ledger
is per connection group, the lake is per stream, and which group carries
which stream lives in the recorder's config, not in the lake — so any
entry covering a hole explains it, and the summary reports both sides (the
ledger's account and the data's) for the operator to judge.

The output is one JSON line per hole:

```json
{"symbol":"BTCUSDT","stream":"kline_1m","day":"2026-12-01","start_ts_ms":1796089200000,"end_ts_ms":1796091000000,"seconds":1800.0,"source":"data-scan","explained":false}
```

The pass summary (log) reports days scanned, holes and their seconds,
unexplained holes and seconds, ledger entries seen and how many were noise,
malformed lines (counted, never fatal), and any file that could not be
read. Holes are data, not a crash: a completed pass exits 0 even with
unexplained holes; 1 when some file couldn't be read; 2 when the pass
couldn't run at all (bad settings, no lake dir).

Designed to run on oryx against the lake (a cron-able one-shot), and later
against a node's ring before shipping — a ring kept in the day-file layout
(chunked mode off) is the same tree shape. A chunked-mode ring stores
`<day>/<HHMM>.jsonl.gz` windows instead of day files and is not this
tool's input; audit those in the lake once the importer has merged them.

## `:9091`

- `/health`: 200 while the heartbeat is under 60 s old, else 503.
- `/status`: the heartbeat, as JSON.
- `/metrics`: Prometheus text:
  - `fks_recorder_messages_total{symbol,stream}`;
  - `fks_recorder_bytes_written_total{symbol,stream}`;
  - `fks_recorder_last_message_age_seconds{symbol,stream}`, absent until the stream's first message;
  - `fks_recorder_connected{group}`;
  - `fks_recorder_reconnects_total{group}`;
  - `fks_recorder_gap_seconds_total{group}`;
  - `fks_recorder_rest_snapshots_total{symbol}` and `fks_recorder_rest_errors_total{symbol}`;
  - `fks_recorder_up` and `fks_recorder_uptime_seconds`;
  - chunked mode only: `fks_recorder_ring_utilization_pct` and `fks_recorder_unshipped_chunks`.
- `/healthz`: the behavioural verdict the continuity node's monitoring
  watches (PHASE1-PLAN Step 2) — 200 only while every subscribed stream is
  within its freshness SLA (< 15 s for bookTicker/markPrice, < 90 s for
  klines-type; `forceOrder` is exempt and judged by its group being
  connected), every connection group is connected, the data-dir filesystem
  is under the ship watermark, and (chunked mode) no unshipped chunk sits on
  a filesystem at that watermark. 503 otherwise, with the failing checks
  named in the body (`checks.streams/connections/disk/ring`), plus per-stream
  ages, the ring's unshipped-chunk count and oldest age, the pruner's last
  result, and per-group gap totals read from the `_gaps/` ledger.

## The two Binance traps

- **Connection: close.** The gateway answers the websocket upgrade with
  `Connection: close` in its 101 response, and strict clients reject that.
  websocket-client is pinned at 1.9.2, and one narrow patch drops only its
  `connection` header check. Status 101 and `Sec-WebSocket-Accept` are still
  verified. The recorder refuses to start if the library's internals changed.
- **The endpoint split.** Futures streams are split across `/market` and
  `/public` base paths, and the legacy combined base acknowledges a market
  subscription but never delivers a message. So each base path gets its own
  connection: liquidations and mark price on `/market`, best bid/ask on
  `/public`. Each one is a "group" in the gap ledger and the metrics.

## Run it

```bash
docker build -f bots/recorder/Dockerfile -t fks-bot-recorder .   # from the repo root
mkdir -p /tmp/rec && chmod 777 /tmp/rec
docker run --rm -e RECORDER_SYMBOLS=BTCUSDT -v /tmp/rec:/data -p 127.0.0.1:9091:9091 fks-bot-recorder
curl -s localhost:9091/status
```

The image runs as uid 1000. A mounted data folder must be writable by it; the
spawner creates each instance's folder that way.

## Tests

```bash
pip install -r bots/recorder/requirements.txt -r bots/recorder/requirements-dev.txt
python -m pytest bots/recorder/tests -q
```

The tests need no network. `.github/workflows/recorder.yml` runs them on pull
requests and publishes `ghcr.io/nuniesmith/fks-bot-recorder` from `main`.
