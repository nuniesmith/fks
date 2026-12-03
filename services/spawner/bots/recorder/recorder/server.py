"""The `:9091` contract every FKS workload serves (EDGE_FACTORY_PLAN §5.2):

  /health   200 while the heartbeat is fresh, else 503
  /metrics  Prometheus text: fks_recorder_* series (the spawner's file-SD
            makes Prometheus scrape it automatically)
  /status   the heartbeat as JSON (the same as _state/status.json)

The continuity node adds one route (PHASE1-PLAN Step 2), which the others
are untouched by:

  /healthz  200 only while the recording is actually healthy: every
            subscribed stream is within its freshness SLA, every connection
            group is connected, the data-dir filesystem is under the ship
            watermark, and (chunked mode) the ring still has headroom. The
            body names which check failed and carries the ring's ship
            state — unshipped chunks, their oldest age, gap totals — so an
            operator (and Stage 3's ship path) can see what an outage cost
            without logging in.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections import defaultdict
from pathlib import Path

from aiohttp import web

from . import chunks
from .core import Recorder, is_sporadic, now_ms

# /health fails when the heartbeat (written at least every 10 s) is older.
HEALTH_STALE_MS = 60_000

# /healthz freshness SLAs, seconds (PHASE1-PLAN Step 2). bookTicker and the
# markPrice feeds tick about once a second; anything else a venue polls or
# pushes slowly (klines and future additions) gets the wide margin.
STREAM_SLA_FAST_S = 15.0
STREAM_SLA_SLOW_S = 90.0


def stream_sla_s(stream_name: str) -> float | None:
    """The freshness SLA for a subscribed stream, or None when the stream is
    exempt from the age test. forceOrder is exempt (is_sporadic): a quiet
    market can go hours without a liquidation, so silence is legal there and
    the stream is judged by its connection group being connected instead.
    `stream_name` is the subscription's full name, as Status.streams keys it
    (`btcusdt@bookTicker`, `!forceOrder@arr`)."""
    if is_sporadic(stream_name):
        return None
    # "btcusdt@bookTicker" -> bookTicker; "!markPrice@arr" -> markPrice@arr
    # (market-wide streams have no symbol part).
    stream = stream_name[1:] if stream_name.startswith("!") else stream_name.split("@", 1)[1]
    if stream == "bookTicker" or stream.startswith("markPrice"):
        return STREAM_SLA_FAST_S
    return STREAM_SLA_SLOW_S


def ledger_gap_totals_s(data_dir: Path) -> dict[str, float]:
    """Seconds of recorded gap per connection group, read from the `_gaps/`
    ledger itself — the authoritative record, which survives restarts (the
    status heartbeat's per-run counter and the chunk metas' best-effort
    window sums do not). One line per gap: {"group", "start_ms", "end_ms"}."""
    totals: dict[str, float] = defaultdict(float)
    try:
        files = sorted((data_dir / "_gaps").glob("*.jsonl"))
    except OSError:
        return {}
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                gap = json.loads(line)
                totals[gap["group"]] += (gap["end_ms"] - gap["start_ms"]) / 1000
            except (ValueError, TypeError, KeyError):
                continue  # a torn or malformed line is not a gap
    return {group: round(seconds, 3) for group, seconds in sorted(totals.items())}


def healthz_payload(rec: Recorder, at_ms: int | None = None) -> tuple[bool, dict]:
    """The /healthz verdict and body: (ok, body). 200 only when every check
    holds; the body always names which one didn't."""
    at_ms = now_ms() if at_ms is None else at_ms
    st = rec.status
    groups = {group: bool(s["connected"]) for group, s in st.groups.items()}
    connections_ok = all(groups.values())

    streams_report = []
    streams_ok = True
    for name, s in st.streams.items():
        sla = stream_sla_s(name)
        connected = groups.get(s["group"], False)
        last = s["last_recv_ts_ms"]
        if last is not None:
            age_s: float | None = round((at_ms - last) / 1000, 3)
        elif sla is None:
            age_s = None  # a liquidation feed that has said nothing yet
        elif connected:
            # No message yet on a connected group: measure from its last
            # connect (the drain treats a connect the same way), falling back
            # to the run's start, so a stream is not born stale.
            anchor = st.groups[s["group"]]["last_connect_ts_ms"] or st.started_at_ms
            age_s = round((at_ms - anchor) / 1000, 3)
        else:
            age_s = None  # never received anything, and not connected
        if sla is None:
            ok = connected  # silence is legal; the group decides
        else:
            ok = age_s is not None and age_s < sla
        streams_ok = streams_ok and ok
        streams_report.append(
            {
                "symbol": s["symbol"],
                "stream": s["stream"],
                "group": s["group"],
                "sporadic": sla is None,
                "sla_s": sla,
                "last_message_age_s": age_s,
                "ok": ok,
            }
        )

    disk_pct = chunks.disk_usage_pct(rec.cfg.data_dir)
    ship_watermark = rec.cfg.chunk_ship_disk_pct
    disk_ok = disk_pct < ship_watermark

    if rec.chunked:
        scan = chunks.scan_chunks(rec.cfg.data_dir)
        unshipped = [c for c in scan if not c.shipped]
        oldest_age_s = (
            round(at_ms / 1000 - min(c.mtime for c in unshipped), 3) if unshipped else None
        )
        # Ring headroom: the pruner's own numbers, not a second opinion. A
        # ring is only in trouble when data that still needs shipping sits on
        # a filesystem at the ship watermark — shipped chunks are freeable,
        # and under the watermark the pruner is keeping pace.
        ring_ok = not (unshipped and disk_pct >= ship_watermark)
        pruner_last = rec.pruner.last_result if rec.pruner is not None else None
        unshipped_count: int | None = len(unshipped)
    else:
        # Day-file mode has no ship stage yet: nothing unshipped can exist.
        unshipped_count = 0
        oldest_age_s = None
        ring_ok = True
        pruner_last = None

    ok = streams_ok and connections_ok and disk_ok and ring_ok
    body = {
        "ok": ok,
        "bot_id": rec.cfg.bot_id,
        "chunked": rec.chunked,
        "checks": {
            "streams": streams_ok,
            "connections": connections_ok,
            "disk": disk_ok,
            "ring": ring_ok,
        },
        "streams": streams_report,
        "connections": [{"group": g, "connected": c} for g, c in sorted(groups.items())],
        "disk": {"used_pct": round(disk_pct, 3), "ship_watermark_pct": ship_watermark},
        "ring": {
            "utilization_pct": round(disk_pct, 3),
            "unshipped_chunks": unshipped_count,
            "oldest_unshipped_age_s": oldest_age_s,
            "pruner_last_result": pruner_last,
        },
        "gap_totals_s": ledger_gap_totals_s(rec.cfg.data_dir),
    }
    return ok, body


def _labels(**kv: str) -> str:
    def esc(v: str) -> str:
        return v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')

    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kv.items()) + "}"


def render_metrics(rec: Recorder, at_ms: int | None = None) -> str:
    at_ms = now_ms() if at_ms is None else at_ms
    st = rec.status
    out: list[str] = []

    def family(name: str, kind: str, help_text: str, samples: list[tuple[str, float]]) -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            if isinstance(value, float) and not math.isfinite(value):
                continue
            out.append(f"{name}{labels} {value}")

    def stream_labels(s: dict) -> str:
        return _labels(symbol=s["symbol"], stream=s["stream"])

    family("fks_recorder_up", "gauge", "1 while the recorder runs.", [("", 1)])
    family(
        "fks_recorder_uptime_seconds", "gauge", "Seconds since this run started.",
        [("", round((at_ms - st.started_at_ms) / 1000, 3))],
    )
    family(
        "fks_recorder_messages_total", "counter", "Messages recorded, by symbol and stream.",
        [(stream_labels(s), s["count"]) for s in st.streams.values()],
    )
    family(
        "fks_recorder_bytes_written_total", "counter", "Bytes written, by symbol and stream.",
        [(stream_labels(s), s["bytes"]) for s in st.streams.values()],
    )
    family(
        "fks_recorder_last_message_age_seconds", "gauge",
        "Seconds since the stream's last message; absent until the first one.",
        [
            (stream_labels(s), round((at_ms - s["last_recv_ts_ms"]) / 1000, 3))
            for s in st.streams.values()
            if s["last_recv_ts_ms"] is not None
        ],
    )
    family(
        "fks_recorder_connected", "gauge", "1 while the connection group is connected.",
        [(_labels(group=g), 1 if s["connected"] else 0) for g, s in st.groups.items()],
    )
    family(
        "fks_recorder_reconnects_total", "counter", "Disconnects, by connection group.",
        [(_labels(group=g), s["disconnects"]) for g, s in st.groups.items()],
    )
    family(
        "fks_recorder_gap_seconds_total", "counter",
        "Seconds recorded in the gap ledger, by connection group.",
        [(_labels(group=g), round(s["gap_ms_total"] / 1000, 3)) for g, s in st.groups.items()],
    )
    family(
        "fks_recorder_rest_snapshots_total", "counter", "REST snapshot polls that succeeded.",
        [(_labels(symbol=sym), s["count"]) for sym, s in st.rest.items()],
    )
    family(
        "fks_recorder_rest_errors_total", "counter", "REST snapshot polls that failed.",
        [(_labels(symbol=sym), s["errors"]) for sym, s in st.rest.items()],
    )
    if rec.chunked:
        # The ring's ship state (chunks.py): what /healthz reports in its
        # `ring` section, as gauges, so the continuity node's utilization and
        # unshipped backlog are alertable without scraping /healthz.
        scan = chunks.scan_chunks(rec.cfg.data_dir)
        family(
            "fks_recorder_ring_utilization_pct", "gauge",
            "Percent used on the filesystem holding the data dir (the ring).",
            [("", round(chunks.disk_usage_pct(rec.cfg.data_dir), 3))],
        )
        family(
            "fks_recorder_unshipped_chunks", "gauge",
            "Chunk files written but not yet acked as shipped (day-file mode never exports this).",
            [("", sum(1 for c in scan if not c.shipped))],
        )
    return "\n".join(out) + "\n"


def make_app(rec: Recorder) -> web.Application:
    async def health(_request: web.Request) -> web.Response:
        age = now_ms() - rec.status.updated_at_ms
        ok = age <= HEALTH_STALE_MS
        return web.json_response(
            {"ok": ok, "bot_id": rec.cfg.bot_id, "heartbeat_age_ms": age},
            status=200 if ok else 503,
        )

    async def metrics(_request: web.Request) -> web.Response:
        return web.Response(text=render_metrics(rec), content_type="text/plain", charset="utf-8")

    async def healthz(_request: web.Request) -> web.Response:
        ok, body = healthz_payload(rec)
        return web.json_response(body, status=200 if ok else 503)

    async def status(_request: web.Request) -> web.Response:
        return web.json_response(rec.status.snapshot())

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/metrics", metrics)
    app.router.add_get("/status", status)
    app.router.add_get("/healthz", healthz)
    return app


async def serve(rec: Recorder, stop: asyncio.Event) -> None:
    runner = web.AppRunner(make_app(rec), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", rec.cfg.port)
    await site.start()
    try:
        await stop.wait()
    finally:
        await runner.cleanup()
