"""The pruner: ack-age retention, the ship and shed watermarks, and the shed
order. The clock and the disk percentage are injected; nothing here touches a
real filesystem's usage."""

import os
from pathlib import Path

from recorder import config
from recorder.chunks import Pruner, ack_path, scan_chunks

NOW = 1_000_000.0


def make_cfg(tmp_path, **env):
    base = {
        "RECORDER_SYMBOLS": "BTCUSDT",
        "DATA_DIR": str(tmp_path / "data"),
        "RECORDER_CHUNK_SECONDS": "300",
    }
    base.update(env)
    return config.load(base)


def make_chunk(
    data_dir,
    stream="bookTicker",
    hhmm="1200",
    day="2026-12-03",
    shipped=False,
    mtime_age_s=0.0,
    ack_age_s=0.0,
):
    """One chunk with its .meta.json (and .ack when shipped), timestamps set
    against the fake NOW."""
    d = data_dir / "BTCUSDT" / stream / day
    d.mkdir(parents=True, exist_ok=True)
    chunk = d / f"{hhmm}.jsonl.gz"
    chunk.write_bytes(b"chunk bytes")
    Path(str(chunk) + ".meta.json").write_text("{}")
    if shipped:
        ack_path(chunk).write_text("")
    for p in (chunk, Path(str(chunk) + ".meta.json")):
        os.utime(p, (NOW - mtime_age_s, NOW - mtime_age_s))
    if shipped:
        ack = ack_path(chunk)
        os.utime(ack, (NOW - ack_age_s, NOW - ack_age_s))
    return chunk


def files_under(data_dir):
    return {p for p in data_dir.rglob("*") if p.is_file()}


def pct_from_files(data, per_file, base):
    """A disk_pct that follows the files actually present, so shedding
    genuinely lowers it: per_file percent per file on disk, plus base."""
    return lambda: len(files_under(data)) * per_file + base


def run_pruner(cfg, disk_pct):
    pruner = Pruner(cfg, disk_pct=disk_pct, now=lambda: NOW)
    result = pruner.run_once()
    return pruner, result


def test_a_shipped_chunk_is_purged_once_its_ack_is_old_enough(tmp_path):
    cfg = make_cfg(tmp_path, RECORDER_CHUNK_ACK_RETENTION_SECONDS="7200")
    data = cfg.data_dir
    old = make_chunk(data, hhmm="1100", shipped=True, ack_age_s=7201)
    fresh = make_chunk(data, hhmm="1105", shipped=True, ack_age_s=600)
    unshipped = make_chunk(data, hhmm="1110")
    _, result = run_pruner(cfg, disk_pct=lambda: 50.0)
    assert not old.exists()
    assert not Path(str(old) + ".meta.json").exists()
    assert not ack_path(old).exists()
    assert fresh.exists() and unshipped.exists()
    assert result == {"at_s": NOW, "disk_pct": 50.0, "purged": 1, "shed": 0}


def test_at_the_ship_watermark_every_shipped_chunk_goes_now_matter_its_age(tmp_path):
    cfg = make_cfg(tmp_path, RECORDER_CHUNK_SHIP_DISK_PCT="85", RECORDER_CHUNK_SHED_DISK_PCT="90")
    data = cfg.data_dir
    shipped = make_chunk(data, shipped=True, ack_age_s=1)  # acked seconds ago
    unshipped = make_chunk(data, hhmm="1205")
    _, result = run_pruner(cfg, disk_pct=lambda: 86.0)
    assert not shipped.exists()
    assert unshipped.exists()
    assert result["purged"] == 1 and result["shed"] == 0


def test_below_the_watermarks_only_old_acks_purge(tmp_path):
    cfg = make_cfg(tmp_path)
    make_chunk(cfg.data_dir, shipped=True, ack_age_s=600)
    _, result = run_pruner(cfg, disk_pct=lambda: 10.0)
    assert result["purged"] == 0


def test_at_the_shed_watermark_the_oldest_unshipped_bookticker_goes_first(tmp_path):
    cfg = make_cfg(tmp_path)
    data = cfg.data_dir
    make_chunk(data, hhmm="0900", shipped=True)
    bt_old = make_chunk(data, stream="bookTicker", hhmm="1000", mtime_age_s=900)
    bt_new = make_chunk(data, stream="bookTicker", hhmm="1005", mtime_age_s=10)
    liquidations = make_chunk(data, stream="forceOrder", hhmm="1000", mtime_age_s=9000)
    snapshots = make_chunk(data, stream="snapshots", hhmm="1000", mtime_age_s=9000)
    _, result = run_pruner(cfg, pct_from_files(data, per_file=25, base=-100))
    assert result["purged"] == 1  # the shipped chunk, freed before anything unshipped
    assert result["shed"] == 1
    assert not bt_old.exists()  # oldest unshipped bookTicker chunk, first in the shed order
    for survivor in (bt_new, liquidations, snapshots):
        assert survivor.exists(), survivor


def test_shedding_eats_through_the_order_before_touching_later_streams(tmp_path):
    cfg = make_cfg(tmp_path)
    data = cfg.data_dir
    make_chunk(data, hhmm="0900", shipped=True)
    bt_old = make_chunk(data, stream="bookTicker", hhmm="1000", mtime_age_s=100)
    bt_new = make_chunk(data, stream="bookTicker", hhmm="1005", mtime_age_s=10)
    # forceOrder is far older, but the shed order puts bookTicker's L2
    # firehose first all the same:
    liquidations = make_chunk(data, stream="forceOrder", hhmm="0800", mtime_age_s=9000)
    snapshots = make_chunk(data, stream="snapshots", hhmm="0800", mtime_age_s=9000)
    _, result = run_pruner(cfg, pct_from_files(data, per_file=10, base=45))
    assert result["purged"] == 1 and result["shed"] == 2
    assert not bt_old.exists() and not bt_new.exists()
    for survivor in (liquidations, snapshots):
        assert survivor.exists(), survivor


def test_the_shed_order_is_configurable(tmp_path):
    cfg = make_cfg(tmp_path, RECORDER_CHUNK_SHED_ORDER="snapshots,bookTicker")
    data = cfg.data_dir
    make_chunk(data, hhmm="0900", shipped=True)
    snapshots = make_chunk(data, stream="snapshots", hhmm="1000")
    book = make_chunk(data, stream="bookTicker", hhmm="1000")
    liquidations = make_chunk(data, stream="forceOrder", hhmm="1000")
    _, result = run_pruner(cfg, pct_from_files(data, per_file=10, base=45))
    assert not snapshots.exists()  # the configured first shed
    for survivor in (book, liquidations):
        assert survivor.exists(), survivor


def test_shedding_stops_as_soon_as_the_watermark_is_back_under(tmp_path):
    calls = {"n": 0}

    def disk_pct():
        calls["n"] += 1
        return 95.0 if calls["n"] <= 3 else 80.0  # under after the first shed

    cfg = make_cfg(tmp_path)
    data = cfg.data_dir
    bt_a = make_chunk(data, stream="bookTicker", hhmm="1000")
    bt_b = make_chunk(data, stream="bookTicker", hhmm="1005")
    bt_c = make_chunk(data, stream="bookTicker", hhmm="1010")
    _, result = run_pruner(cfg, disk_pct)
    assert result["shed"] == 1
    assert bt_b.exists() and bt_c.exists() and not bt_a.exists()


def test_a_leftover_partial_tmp_write_is_swept(tmp_path):
    cfg = make_cfg(tmp_path)
    data = cfg.data_dir
    make_chunk(data)
    stale = data / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1100.jsonl.gz.tmp"
    stale.write_bytes(b"crashed mid-write")
    os.utime(stale, (NOW - 700, NOW - 700))
    fresh = data / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1205.jsonl.gz.tmp"
    fresh.write_bytes(b"being written right now")
    run_pruner(cfg, disk_pct=lambda: 50.0)
    assert not stale.exists()
    assert fresh.exists()


def test_the_pruner_leaves_day_files_and_the_oi_backfill_alone(tmp_path):
    cfg = make_cfg(tmp_path)
    data = cfg.data_dir
    day_file = data / "BTCUSDT" / "bookTicker" / "2026-12-02.jsonl.gz"
    day_file.parent.mkdir(parents=True, exist_ok=True)
    day_file.write_bytes(b"a closed day from a chunk-less run")
    backfill = data / "BTCUSDT" / "snapshots" / "2026-11-25.jsonl"
    backfill.parent.mkdir(parents=True, exist_ok=True)
    backfill.write_text("{}\n")
    run_pruner(cfg, disk_pct=lambda: 95.0)  # even at the shed watermark
    assert day_file.exists() and backfill.exists()
    assert scan_chunks(data) == []