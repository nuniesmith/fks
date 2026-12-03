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
