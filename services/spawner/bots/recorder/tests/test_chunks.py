"""Chunked write mode (chunks.py): rotation, meta contents, atomicity, and
the ack convention the later ship stage builds on."""

import gzip
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from recorder import core
from recorder.chunks import (
    ChunkWriter,
    ack_path,
    exchange_ts_of,
    is_shipped,
    scan_chunks,
)

W = 300_000  # the plan's 300 s window, in ms
T0 = int(datetime.fromisoformat("2026-12-03T12:00:00").replace(tzinfo=timezone.utc).timestamp() * 1000)


def ms(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp() * 1000)


def hhmm_of(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%H%M")


def line(recv_ms: int, data: dict | None = None, stream: str = "btcusdt@bookTicker") -> str:
    return json.dumps(
        {"recv_ts_ms": recv_ms, "stream": stream, "data": data if data is not None else {}},
        separators=(",", ":"),
    )


def make_writer(tmp_path, chunk_seconds=300, gap_seconds=None):
    """A chunk writer whose clock the test drives: no sleeping, rotation
    happens when the test advances `fake['now']` and calls rotate_if_due."""
    fake = {"now": T0}
    w = ChunkWriter(
        tmp_path / "BTCUSDT" / "bookTicker",
        symbol="BTCUSDT",
        stream="btcusdt@bookTicker",
        chunk_seconds=chunk_seconds,
        gap_seconds=gap_seconds,
        clock=lambda: fake["now"],
    )
    return w, fake


def meta_of(chunk: Path) -> dict:
    return json.loads(Path(str(chunk) + ".meta.json").read_text())


def test_a_chunk_is_never_visible_under_its_final_name_before_it_is_complete(tmp_path):
    w, fake = make_writer(tmp_path)
    final = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    w.write(line(T0 + 1000, {"E": T0 + 999}), T0 + 1000)
    w.flush()  # the bytes exist — but only in the .tmp file
    assert not final.exists()
    assert Path(str(final) + ".tmp").exists()
    fake["now"] = T0 + W
    w.rotate_if_due()
    assert final.exists()
    assert not Path(str(final) + ".tmp").exists()


def test_chunk_bytes_and_meta(tmp_path):
    w, fake = make_writer(tmp_path)
    # exchange_ts_ms is what the drain passes (the venue's own event time);
    # the line's payload carries it too, as the lake's rows always have.
    w.write(line(T0 + 1000, {"E": T0 + 1200}), T0 + 1000, exchange_ts_ms=T0 + 1200)
    w.write(line(T0 + 2000, {"E": T0 + 1100}), T0 + 2000, exchange_ts_ms=T0 + 1100)
    fake["now"] = T0 + W
    w.rotate_if_due()
    final = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    raw = final.read_bytes()
    # the day writer's envelope and compression, unchanged
    assert [json.loads(x) for x in gzip.decompress(raw).decode().splitlines()] == [
        {"recv_ts_ms": T0 + 1000, "stream": "btcusdt@bookTicker", "data": {"E": T0 + 1200}},
        {"recv_ts_ms": T0 + 2000, "stream": "btcusdt@bookTicker", "data": {"E": T0 + 1100}},
    ]
    assert meta_of(final) == {
        "stream": "btcusdt@bookTicker",
        "symbol": "BTCUSDT",
        "exchange_ts_min": T0 + 1100,
        "exchange_ts_max": T0 + 1200,
        "recv_ts_min": T0 + 1000,
        "recv_ts_max": T0 + 2000,
        "row_count": 2,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "gap_seconds_in_chunk": 0.0,
    }


def test_rotation_follows_the_injected_clock_and_keeps_writing(tmp_path):
    w, fake = make_writer(tmp_path)
    w.write(line(T0 + 1000), T0 + 1000)
    fake["now"] = T0 + W + 1000  # the 12:00 window has elapsed
    w.rotate_if_due()
    closed = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    nxt = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1205.jsonl.gz"
    assert closed.exists() and not nxt.exists()
    w.write(line(T0 + W + 2000), T0 + W + 2000)  # lands in the open 12:05 chunk
    fake["now"] = T0 + 2 * W
    w.rotate_if_due()
    assert gzip.decompress(nxt.read_bytes()).decode() == line(T0 + W + 2000) + "\n"


def test_a_window_with_no_messages_still_closes_as_an_empty_chunk(tmp_path):
    w, fake = make_writer(tmp_path)
    w.write(line(T0 + 1000), T0 + 1000)
    fake["now"] = T0 + 2 * W + 1000  # the 12:05 window elapses with nothing arriving
    w.rotate_if_due()
    empty = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1205.jsonl.gz"
    assert meta_of(empty)["row_count"] == 0
    assert meta_of(empty)["recv_ts_min"] is None and meta_of(empty)["exchange_ts_max"] is None
    assert gzip.decompress(empty.read_bytes()) == b""
    # and the writer moved on to the 12:10 window, still open
    assert w.window_start_ms == T0 + 2 * W


def test_a_message_older_than_the_open_window_stays_in_it(tmp_path):
    # The receive clock can wobble; a late line must not reopen a closed
    # chunk or leap backwards through the day dirs.
    w, fake = make_writer(tmp_path)
    w.write(line(T0 + 1000), T0 + 1000)
    w.write(line(T0 - 500), T0 - 500)
    fake["now"] = T0 + W
    w.rotate_if_due()
    final = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    assert meta_of(final)["row_count"] == 2
    assert meta_of(final)["recv_ts_min"] == T0 - 500


def test_a_window_a_previous_run_already_closed_gets_a_suffix(tmp_path):
    # Restart mid-window: the previous run finalized its (partial) chunk;
    # this run's lines for the same window must not overwrite it.
    w, fake = make_writer(tmp_path)
    earlier = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    earlier.parent.mkdir(parents=True, exist_ok=True)
    earlier.write_bytes(b"earlier run's chunk")
    w.write(line(T0 + 1000), T0 + 1000)
    fake["now"] = T0 + W
    w.rotate_if_due()
    suffix = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200-1.jsonl.gz"
    assert earlier.read_bytes() == b"earlier run's chunk"
    assert meta_of(suffix)["row_count"] == 1
    assert meta_of(suffix)["stream"] == "btcusdt@bookTicker"


def test_close_finalizes_the_open_chunk_at_shutdown(tmp_path):
    w, fake = make_writer(tmp_path)
    w.write(line(T0 + 1000), T0 + 1000)
    w.close()
    final = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    assert final.exists()
    assert meta_of(final)["recv_ts_max"] == T0 + 1000
    w.close()  # idempotent, like DayWriter's


def test_gap_seconds_come_from_the_injected_gap_lookup(tmp_path):
    calls = []

    def gap_seconds(start_ms, end_ms):
        calls.append((start_ms, end_ms))
        return 2.5

    w, fake = make_writer(tmp_path, gap_seconds=gap_seconds)
    w.write(line(T0 + 1000), T0 + 1000)
    fake["now"] = T0 + W
    w.rotate_if_due()
    assert calls == [(T0, T0 + W)]
    final = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    assert meta_of(final)["gap_seconds_in_chunk"] == 2.5


def test_exchange_ts_of_reads_the_venues_own_fields():
    assert exchange_ts_of({"E": 5}) == 5
    assert exchange_ts_of({"time": 7}) == 7
    assert exchange_ts_of([{"E": 9}, {"E": 4}]) == 9  # the @arr feeds' bare list
    assert exchange_ts_of({"E": True}) is None  # a bool is not a timestamp
    assert exchange_ts_of({}) is None
    assert exchange_ts_of("nope") is None


def test_a_payload_without_an_event_time_gets_null_exchange_ts(tmp_path):
    w, fake = make_writer(tmp_path)
    w.write(line(T0 + 1000, {"no": "event time"}), T0 + 1000)
    fake["now"] = T0 + W
    w.rotate_if_due()
    final = tmp_path / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    assert meta_of(final)["exchange_ts_min"] is None
    assert meta_of(final)["exchange_ts_max"] is None


def test_the_ack_convention_marks_a_chunk_shipped(tmp_path):
    chunk = tmp_path / "1200.jsonl.gz"
    chunk.write_bytes(b"x")
    assert not is_shipped(chunk)
    assert ack_path(chunk) == tmp_path / "1200.jsonl.gz.ack"
    ack_path(chunk).write_text("")  # what the ship stage will do
    assert is_shipped(chunk)


def test_scan_chunks_sees_only_real_chunks(tmp_path):
    data = tmp_path / "data"
    real = data / "BTCUSDT" / "bookTicker" / "2026-12-03"
    real.mkdir(parents=True)
    (real / "1200.jsonl.gz").write_bytes(b"chunk")
    (real / "1205.jsonl.gz.meta.json").write_text("{}")
    (real / "1205.jsonl.gz").write_bytes(b"chunk")  # a second one, no meta needed
    (real / "2026-12-02.jsonl.gz").write_bytes(b"a legacy closed day file")
    (real / "2026-12-02.jsonl").write_bytes(b"a day file, not yet gzipped")
    (real / "1210.jsonl.gz.tmp").write_bytes(b"a partial write")
    snapshots = data / "BTCUSDT" / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    (snapshots / "2026-11-25.jsonl").write_bytes(b"oi backfill")
    found = scan_chunks(data)
    assert [c.path.name for c in found] == ["1200.jsonl.gz", "1205.jsonl.gz"]
    assert (found[0].symbol, found[0].stream, found[0].day) == ("BTCUSDT", "bookTicker", "2026-12-03")
    assert all(not c.shipped for c in found)
    assert scan_chunks(tmp_path / "nothing") == []


# ---------------------------------------------------------------- the recorder


def test_chunkless_mode_keeps_the_day_writers_and_no_pruner(make_cfg):
    rec = core.Recorder(make_cfg())
    assert all(isinstance(w, core.DayWriter) for w in rec.all_writers())
    assert rec.pruner is None


def test_chunked_recorder_writes_chunks_and_meta_with_the_groups_gap_time(make_cfg):
    rec = core.Recorder(make_cfg(RECORDER_CHUNK_SECONDS="300"))
    assert all(isinstance(w, ChunkWriter) for w in rec.all_writers())
    assert rec.pruner is not None
    t0 = (core.now_ms() // W + 2) * W  # a window boundary comfortably ahead
    day = core.utc_day(t0)
    chunk = rec.cfg.data_dir / "BTCUSDT" / "bookTicker" / day / f"{hhmm_of(t0)}.jsonl.gz"

    def msg(recv_ms, data):
        return ("msg", recv_ms, json.dumps({"stream": "btcusdt@bookTicker", "data": data}))

    steps = [
        ("event", "connected", t0 + 500),
        msg(t0 + 1000, {"E": t0 + 1000}),
        ("event", "disconnected", t0 + 2000),
        ("event", "connected", t0 + 5000),
        msg(t0 + W + 1000, {"E": t0 + W + 1000}),  # crossing the boundary rotates
    ]
    from test_recorder import drive

    drive(rec, "public", steps)
    raw = chunk.read_bytes()
    meta = meta_of(chunk)
    assert meta["row_count"] == 1
    assert (meta["recv_ts_min"], meta["recv_ts_max"]) == (t0 + 1000, t0 + 1000)
    assert meta["sha256"] == hashlib.sha256(raw).hexdigest()
    # the startup gap (until the first connect) and the disconnect, as the
    # ledger recorded them, overlap the window:
    recorded = []
    for f in sorted((rec.cfg.data_dir / "_gaps").glob("*.jsonl")):
        recorded += [json.loads(x) for x in f.read_text().splitlines()]
    expected_ms = sum(
        max(0, min(g["end_ms"], t0 + W) - max(g["start_ms"], t0)) for g in recorded
    )
    assert meta["gap_seconds_in_chunk"] == round(expected_ms / 1000, 3)
    assert expected_ms > 0, "the test needs gaps inside the window to mean anything"
    # and the shutdown finalized the open next-window chunk too
    nxt = rec.cfg.data_dir / "BTCUSDT" / "bookTicker" / day / f"{hhmm_of(t0 + W)}.jsonl.gz"
    assert meta_of(nxt)["row_count"] == 1