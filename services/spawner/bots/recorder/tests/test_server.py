import asyncio
import json
import os

import pytest

from aiohttp.test_utils import TestClient, TestServer

from recorder import chunks, core, server


def call(rec, path):
    async def go():
        async with TestClient(TestServer(server.make_app(rec))) as client:
            r = await client.get(path)
            body = await (r.json() if path != "/metrics" else r.text())
            return r.status, body

    return asyncio.run(go())


def test_health_follows_the_heartbeat(make_cfg):
    rec = core.Recorder(make_cfg(FKS_BOT_ID="rec-1"))
    rec.status.write()
    status, body = call(rec, "/health")
    assert status == 200 and body["ok"] is True and body["bot_id"] == "rec-1"
    rec.status.updated_at_ms -= server.HEALTH_STALE_MS + 1000
    status, body = call(rec, "/health")
    assert status == 503 and body["ok"] is False


def test_status_serves_the_heartbeat(make_cfg):
    rec = core.Recorder(make_cfg(RECORDER_SYMBOLS="BTCUSDT,ETHUSDT"))
    status, body = call(rec, "/status")
    assert status == 200
    assert body["symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert set(body["groups"]) == {"market", "public"}
    assert "ethusdt@bookTicker" in body["streams"]


def test_metrics_carry_the_recorder_series(make_cfg):
    rec = core.Recorder(make_cfg())
    status, text = call(rec, "/metrics")
    assert status == 200
    for line in [
        "fks_recorder_up 1",
        'fks_recorder_messages_total{symbol="BTCUSDT",stream="forceOrder"} 0',
        'fks_recorder_bytes_written_total{symbol="BTCUSDT",stream="bookTicker"} 0',
        'fks_recorder_connected{group="market"} 0',
        'fks_recorder_reconnects_total{group="public"} 0',
        'fks_recorder_gap_seconds_total{group="market"} 0.0',
        'fks_recorder_rest_snapshots_total{symbol="BTCUSDT"} 0',
        'fks_recorder_rest_errors_total{symbol="BTCUSDT"} 0',
    ]:
        assert line in text.splitlines(), line
    # no age until the stream has said something
    assert "fks_recorder_last_message_age_seconds{" not in text


def test_message_age_is_measured_from_the_last_message(make_cfg):
    rec = core.Recorder(make_cfg())
    s = rec.status.streams["btcusdt@bookTicker"]
    s["last_recv_ts_ms"] = 1_000_000
    text = server.render_metrics(rec, at_ms=1_002_500)
    assert 'fks_recorder_last_message_age_seconds{symbol="BTCUSDT",stream="bookTicker"} 2.5' in text.splitlines()


# ---------------------------------------------------------------------------
# /healthz — the continuity node's behavioural verdict (PHASE1-PLAN Step 2).
# The existing /health, /status and /metrics tests above are unchanged by it.
# ---------------------------------------------------------------------------


def make_healthy(rec):
    """Every group connected and every stream heard from a second ago."""
    now = core.now_ms()
    for group in rec.status.groups.values():
        group["connected"] = True
        group["last_connect_ts_ms"] = now
    for s in rec.status.streams.values():
        s["last_recv_ts_ms"] = now - 1_000


def test_stream_sla_classes():
    # fast: bookTicker and the markPrice feeds; slow: anything else that
    # ticks (klines-type, future polls); None: silence is legal.
    assert server.stream_sla_s("btcusdt@bookTicker") == server.STREAM_SLA_FAST_S
    assert server.stream_sla_s("btcusdt@markPrice@1s") == server.STREAM_SLA_FAST_S
    assert server.stream_sla_s("!markPrice@arr") == server.STREAM_SLA_FAST_S
    assert server.stream_sla_s("btcusdt@kline_1m") == server.STREAM_SLA_SLOW_S
    assert server.stream_sla_s("btcusdt@forceOrder") is None
    assert server.stream_sla_s("!forceOrder@arr") is None


def test_healthz_healthy_when_every_check_holds(make_cfg):
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    status, body = call(rec, "/healthz")
    assert status == 200 and body["ok"] is True
    assert all(body["checks"].values())
    ages = {s["stream"]: s["last_message_age_s"] for s in body["streams"]}
    assert set(ages) == {"bookTicker", "markPrice@1s", "forceOrder"}
    assert body["gap_totals_s"] == {}
    assert body["chunked"] is False


def test_healthz_freshness_sla_per_stream_type(make_cfg):
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    now = core.now_ms()
    # bookTicker (fast SLA, 15 s) stale -> 503 naming the streams check...
    rec.status.streams["btcusdt@bookTicker"]["last_recv_ts_ms"] = now - 20_000
    status, body = call(rec, "/healthz")
    assert status == 503 and body["checks"]["streams"] is False
    assert body["checks"]["connections"] and body["checks"]["disk"] and body["checks"]["ring"]
    by_stream = {s["stream"]: s for s in body["streams"]}
    assert by_stream["bookTicker"]["ok"] is False
    assert by_stream["bookTicker"]["sla_s"] == server.STREAM_SLA_FAST_S
    # ...and markPrice at the same age fails too...
    rec.status.streams["btcusdt@bookTicker"]["last_recv_ts_ms"] = now - 1_000
    rec.status.streams["btcusdt@markPrice@1s"]["last_recv_ts_ms"] = now - 20_000
    status, body = call(rec, "/healthz")
    assert status == 503 and body["checks"]["streams"] is False
    # ...while a klines-type stream (slow SLA, 90 s) at 45 s is still fresh.
    rec.status.streams["btcusdt@markPrice@1s"]["last_recv_ts_ms"] = now - 1_000
    rec.status.streams["btcusdt@kline_1m"] = {
        "symbol": "BTCUSDT", "stream": "kline_1m", "group": "public",
        "count": 0, "bytes": 0, "last_recv_ts_ms": now - 45_000,
    }
    status, body = call(rec, "/healthz")
    assert status == 200
    # At 100 s it is past even the slow SLA.
    rec.status.streams["btcusdt@kline_1m"]["last_recv_ts_ms"] = now - 100_000
    status, body = call(rec, "/healthz")
    assert status == 503 and body["checks"]["streams"] is False


def test_healthz_never_received_is_aged_from_the_connect_not_stale(make_cfg):
    # A stream that connected seconds ago but has not delivered yet is not
    # born stale: its age is measured from the connect.
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    rec.status.streams["btcusdt@bookTicker"]["last_recv_ts_ms"] = None
    status, body = call(rec, "/healthz")
    assert status == 200
    by_stream = {s["stream"]: s for s in body["streams"]}
    assert 0 <= by_stream["bookTicker"]["last_message_age_s"] < server.STREAM_SLA_FAST_S


def test_healthz_forceorder_silence_is_legal(make_cfg):
    # Liquidations can stop for hours on a quiet market: forceOrder is judged
    # by its connection group being connected, never by its age.
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    rec.status.streams["btcusdt@forceOrder"]["last_recv_ts_ms"] = None
    status, body = call(rec, "/healthz")
    assert status == 200
    force = next(s for s in body["streams"] if s["stream"] == "forceOrder")
    assert force["sporadic"] is True and force["sla_s"] is None
    assert force["last_message_age_s"] is None and force["ok"] is True
    # But a disconnected group fails it, silence or not...
    rec.status.groups["market"]["connected"] = False
    status, body = call(rec, "/healthz")
    assert status == 503
    force = next(s for s in body["streams"] if s["stream"] == "forceOrder")
    assert force["ok"] is False and body["checks"]["connections"] is False


def test_healthz_disconnected_group_fails(make_cfg):
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    rec.status.groups["public"]["connected"] = False
    status, body = call(rec, "/healthz")
    assert status == 503 and body["checks"]["connections"] is False
    assert {c["group"]: c["connected"] for c in body["connections"]} == {
        "market": True, "public": False,
    }


def test_healthz_disk_at_the_ship_watermark_fails(make_cfg, monkeypatch):
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    monkeypatch.setattr(chunks, "disk_usage_pct", lambda _dir: 84.9)
    status, body = call(rec, "/healthz")
    assert status == 200 and body["checks"]["disk"] is True
    assert body["disk"]["ship_watermark_pct"] == 85
    # At the watermark itself the verdict fails (used must be < the watermark).
    monkeypatch.setattr(chunks, "disk_usage_pct", lambda _dir: 85.0)
    status, body = call(rec, "/healthz")
    assert status == 503 and body["checks"]["disk"] is False
    assert body["disk"]["used_pct"] == 85.0


def make_chunk(data_dir, symbol="BTCUSDT", stream="bookTicker", day="2026-12-03",
               hhmm="1205", shipped=False, age_s=600):
    """One closed chunk the way the writer leaves it, its mtime `age_s` old."""
    path = data_dir / symbol / stream / day / f"{hhmm}.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    old = chunks._default_clock_ms() / 1000 - age_s
    os.utime(path, (old, old))
    (path.parent / f"{hhmm}.jsonl.gz.meta.json").write_text(
        json.dumps({"stream": stream, "symbol": symbol, "row_count": 1}), encoding="utf-8"
    )
    if shipped:
        chunks.ack_path(path).write_bytes(b"")
        os.utime(chunks.ack_path(path), (old, old))
    return path


def test_healthz_ring_fields_in_chunked_mode(make_cfg, monkeypatch):
    rec = core.Recorder(make_cfg(RECORDER_CHUNK_SECONDS="300"))
    make_healthy(rec)
    assert rec.chunked and rec.pruner is not None
    make_chunk(rec.cfg.data_dir, shipped=False, age_s=600)
    monkeypatch.setattr(chunks, "disk_usage_pct", lambda _dir: 50.0)
    status, body = call(rec, "/healthz")
    assert status == 200
    assert body["chunked"] is True
    assert body["ring"]["unshipped_chunks"] == 1
    assert 590 <= body["ring"]["oldest_unshipped_age_s"] <= 610
    assert body["ring"]["pruner_last_result"] is None  # the pruner has not run yet
    assert body["ring"]["utilization_pct"] == 50.0
    # An .ack makes the chunk shipped: the backlog empties, the age nulls.
    chunks.ack_path(
        rec.cfg.data_dir / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1205.jsonl.gz"
    ).write_bytes(b"")
    status, body = call(rec, "/healthz")
    assert status == 200
    assert body["ring"]["unshipped_chunks"] == 0
    assert body["ring"]["oldest_unshipped_age_s"] is None


def test_healthz_ring_fails_when_unshipped_sits_at_the_watermark(make_cfg, monkeypatch):
    rec = core.Recorder(make_cfg(RECORDER_CHUNK_SECONDS="300"))
    make_healthy(rec)
    # At the ship watermark with a shipped-only ring the pruner still has an
    # out (it can free every shipped chunk): the ring check holds...
    make_chunk(rec.cfg.data_dir, hhmm="1210", shipped=True)
    monkeypatch.setattr(chunks, "disk_usage_pct", lambda _dir: 85.0)
    status, body = call(rec, "/healthz")
    assert status == 503  # the disk check fails at the watermark...
    assert body["checks"]["disk"] is False and body["checks"]["ring"] is True
    assert body["ring"]["unshipped_chunks"] == 0
    # ...and with unshipped data on a full filesystem nothing can free it:
    # that is the ring check failing, independently of the disk check.
    make_chunk(rec.cfg.data_dir, hhmm="1215", shipped=False)
    status, body = call(rec, "/healthz")
    assert status == 503 and body["checks"]["ring"] is False
    assert body["ring"]["unshipped_chunks"] == 1


def test_healthz_day_file_mode_reports_no_ship_state(make_cfg):
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    status, body = call(rec, "/healthz")
    assert status == 200 and body["chunked"] is False
    assert body["ring"]["unshipped_chunks"] == 0
    assert body["ring"]["oldest_unshipped_age_s"] is None
    assert body["ring"]["pruner_last_result"] is None


def test_healthz_gap_totals_come_from_the_ledger(make_cfg):
    rec = core.Recorder(make_cfg())
    make_healthy(rec)
    gaps_dir = rec.cfg.data_dir / "_gaps"
    gaps_dir.mkdir(parents=True, exist_ok=True)
    (gaps_dir / "2026-12-02.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"group": "public", "start_ms": 1_000, "end_ms": 61_000, "reason": "disconnect"}),
                json.dumps({"group": "market", "start_ms": 2_000, "end_ms": 32_000, "reason": "stall"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # A torn final line (a crash mid-append) is skipped, not counted.
    (gaps_dir / "2026-12-03.jsonl").write_text('{"group":"public","start_ms":\n', encoding="utf-8")
    status, body = call(rec, "/healthz")
    assert status == 200
    assert body["gap_totals_s"] == {"market": 30.0, "public": 60.0}


def test_metrics_carry_the_ring_gauges_only_in_chunked_mode(make_cfg):
    day_rec = core.Recorder(make_cfg())
    _, day_text = call(day_rec, "/metrics")
    assert "fks_recorder_ring_utilization_pct" not in day_text
    assert "fks_recorder_unshipped_chunks" not in day_text

    rec = core.Recorder(make_cfg(RECORDER_CHUNK_SECONDS="300"))
    make_chunk(rec.cfg.data_dir)
    _, text = call(rec, "/metrics")
    assert 'fks_recorder_ring_utilization_pct{} ' in text or "fks_recorder_ring_utilization_pct " in text
    assert "fks_recorder_unshipped_chunks{} 1" in text or "fks_recorder_unshipped_chunks 1" in text
