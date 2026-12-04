"""The importer: age guard, validation/quarantine, the merge into the day
writer's layout, and idempotent re-import. Local files and a fake clock
only."""

import gzip
import hashlib
import json
import os
import threading
from pathlib import Path

import pytest

from recorder import importer
from recorder.staging import staged_chunk_name

NOW = 1_000_000.0

SYMBOL, STREAM, DAY = "BTCUSDT", "bookTicker", "2026-12-03"


def envelope_line(recv_ms: int, data=None) -> str:
    return json.dumps(
        {"recv_ts_ms": recv_ms, "stream": "btcusdt@bookTicker", "data": data if data is not None else {"E": recv_ms}},
        separators=(",", ":"),
    )


def import_cfg(tmp_path, **over) -> importer.ImportConfig:
    cfg = {
        "staging_dir": tmp_path / "staging",
        "lake_dir": tmp_path / "lake",
        "min_age_seconds": 30,
        "interval_seconds": 60,
    }
    cfg.update(over)
    return importer.ImportConfig(**cfg)


def stage_pair(
    tmp_path,
    lines=(),
    symbol=SYMBOL,
    stream=STREAM,
    day=DAY,
    hhmm="1200",
    age_s=100.0,
    sha=None,
    row_count=None,
    payload=None,
) -> tuple[Path, Path]:
    """A staged chunk + meta pair, timestamps set against NOW. sha and
    row_count default to the chunk's real values; pass wrong ones to
    corrupt the pair. Pass `payload` to stage raw bytes instead of the
    gzipped `lines`."""
    if payload is None:
        payload = gzip.compress(("\n".join(lines) + "\n").encode("utf-8")) if lines else gzip.compress(b"")
    name = staged_chunk_name(symbol, stream, day, f"{hhmm}.jsonl.gz")
    chunk = tmp_path / "staging" / name
    chunk.parent.mkdir(parents=True, exist_ok=True)
    chunk.write_bytes(payload)
    meta = tmp_path / "staging" / (name + ".meta.json")
    meta.write_text(
        json.dumps(
            {
                "stream": "btcusdt@bookTicker",
                "symbol": symbol,
                "row_count": len(lines) if row_count is None else row_count,
                "sha256": hashlib.sha256(payload).hexdigest() if sha is None else sha,
            }
        )
    )
    stamp = NOW - age_s
    os.utime(chunk, (stamp, stamp))
    os.utime(meta, (stamp, stamp))
    return chunk, meta


def day_lines(lake: Path, day=DAY, gz=True) -> list[str]:
    path = lake / SYMBOL / STREAM / (f"{day}.jsonl.gz" if gz else f"{day}.jsonl")
    if gz:
        with gzip.open(path, "rt") as fh:
            return [line.rstrip("\n") for line in fh]
    with open(path, "rt") as fh:
        return [line.rstrip("\n") for line in fh]


def run(cfg, **kw):
    return importer.run_pass(cfg, now=lambda: NOW, **kw)


# --------------------------------------------------------------- age guard


def test_a_pair_younger_than_the_age_guard_is_skipped_not_quarantined(tmp_path):
    cfg = import_cfg(tmp_path)
    stage_pair(tmp_path, lines=[envelope_line(5)], age_s=10, sha="corrupt")  # also invalid

    result = run(cfg)

    assert result.skipped_young == 1 and result.quarantined == 0 and result.merged == 0
    staged = list((tmp_path / "staging").glob("BTCUSDT__*"))
    assert len(staged) == 2  # chunk and meta, still staged for the next pass
    assert not (tmp_path / "staging" / "quarantine").exists()


def test_a_pair_old_enough_is_processed(tmp_path):
    cfg = import_cfg(tmp_path)
    stage_pair(tmp_path, lines=[envelope_line(5)], age_s=100)

    result = run(cfg)

    assert result.merged == 1 and result.skipped_young == 0
    assert (tmp_path / "staging" / "quarantine").exists() is False


# ------------------------------------------------------------- validation


def test_a_sha_mismatch_is_quarantined_with_no_ack(tmp_path):
    cfg = import_cfg(tmp_path)
    chunk, meta = stage_pair(tmp_path, lines=[envelope_line(5)], sha="0" * 64)

    result = run(cfg)

    assert result.quarantined == 1 and result.merged == 0
    quarantined = sorted(p.name for p in (tmp_path / "staging" / "quarantine").iterdir())
    assert quarantined == [chunk.name, meta.name]
    assert not (tmp_path / "staging" / (chunk.name + ".ack")).exists()
    assert not (tmp_path / "lake" / SYMBOL).exists()  # nothing reached the lake


def test_a_non_gzip_payload_is_quarantined_with_no_ack(tmp_path):
    cfg = import_cfg(tmp_path)
    chunk, meta = stage_pair(tmp_path, lines=[envelope_line(5)], payload=b"definitely not gzip", sha="0" * 64)

    result = run(cfg)

    assert result.quarantined == 1 and result.merged == 0 and result.failures == 0
    quarantined = sorted(p.name for p in (tmp_path / "staging" / "quarantine").iterdir())
    assert quarantined == [chunk.name, meta.name]
    assert not (tmp_path / "staging" / (chunk.name + ".ack")).exists()
    assert not (tmp_path / "lake" / SYMBOL).exists()  # nothing reached the lake


def test_a_row_count_mismatch_is_quarantined_with_no_ack(tmp_path):
    cfg = import_cfg(tmp_path)
    stage_pair(tmp_path, lines=[envelope_line(5), envelope_line(6)], row_count=1)

    result = run(cfg)

    assert result.quarantined == 1 and result.merged == 0
    assert (tmp_path / "staging" / "quarantine" / "BTCUSDT__bookTicker__2026-12-03__1200.jsonl.gz").exists()


def test_a_quarantine_collision_gets_a_suffix(tmp_path):
    cfg = import_cfg(tmp_path)
    first, _ = stage_pair(tmp_path, lines=[envelope_line(5)], sha="bad")
    second, _ = stage_pair(tmp_path, lines=[envelope_line(6)], sha="bad", hhmm="1205")
    # force the same name on both: pre-fill the quarantine with the first's name
    (tmp_path / "staging" / "quarantine").mkdir()
    (tmp_path / "staging" / "quarantine" / first.name).write_bytes(b"earlier")

    run(cfg)

    names = sorted(p.name for p in (tmp_path / "staging" / "quarantine").iterdir())
    assert first.name in names and f"{first.name}-1" in names


def test_a_staged_chunk_without_meta_is_left_alone(tmp_path):
    cfg = import_cfg(tmp_path)
    chunk, meta = stage_pair(tmp_path, lines=[envelope_line(5)])
    meta.unlink()

    result = run(cfg)

    assert result.merged == 0 and result.quarantined == 0
    assert chunk.exists()  # the shipper re-sends both; this copy waits


# ------------------------------------------------------------------ merge


def existing_day(tmp_path, lines, gz=True) -> Path:
    tree = tmp_path / "lake" / SYMBOL / STREAM
    tree.mkdir(parents=True, exist_ok=True)
    path = tree / f"{DAY}.jsonl.gz" if gz else tree / f"{DAY}.jsonl"
    if gz:
        path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode("utf-8")))
    else:
        path.write_text("\n".join(lines) + "\n")
    return path


def test_merge_sorts_by_recv_ts_and_collapses_verbatim_duplicates(tmp_path):
    cfg = import_cfg(tmp_path)
    # The day writer appends in receive order; a reconnect can leave the
    # file unordered. Existing: out of order, one line the chunk repeats.
    existing_day(tmp_path, [envelope_line(9000), envelope_line(1000), envelope_line(5000)])
    chunk_lines = [envelope_line(5000), envelope_line(3000), envelope_line(7000)]
    stage_pair(tmp_path, lines=chunk_lines)

    result = run(cfg)

    assert result.merged == 1
    merged = day_lines(tmp_path / "lake")
    recv = [json.loads(x)["recv_ts_ms"] for x in merged]
    assert recv == sorted(recv)
    assert merged == [
        envelope_line(1000),
        envelope_line(3000),
        envelope_line(5000),  # once: the chunk's copy of the day's line collapsed
        envelope_line(7000),
        envelope_line(9000),
    ]
    assert not list((tmp_path / "lake" / SYMBOL / STREAM).glob("*.import-tmp"))


def test_merge_creates_the_day_file_when_absent(tmp_path):
    cfg = import_cfg(tmp_path)
    stage_pair(tmp_path, lines=[envelope_line(5), envelope_line(3)])

    run(cfg)

    assert day_lines(tmp_path / "lake") == [envelope_line(3), envelope_line(5)]


def test_merge_into_an_open_day_file_stays_jsonl(tmp_path):
    cfg = import_cfg(tmp_path)
    existing_day(tmp_path, [envelope_line(1)], gz=False)
    stage_pair(tmp_path, lines=[envelope_line(2)])

    run(cfg)

    tree = tmp_path / "lake" / SYMBOL / STREAM
    assert (tree / f"{DAY}.jsonl").exists() and not (tree / f"{DAY}.jsonl.gz").exists()
    assert day_lines(tmp_path / "lake", gz=False) == [envelope_line(1), envelope_line(2)]


def test_an_empty_chunk_merges_as_nothing_and_still_acks(tmp_path):
    cfg = import_cfg(tmp_path)
    existing_day(tmp_path, [envelope_line(1)])
    stage_pair(tmp_path, lines=[])  # a window nobody recorded in

    result = run(cfg)

    assert result.merged == 1
    assert day_lines(tmp_path / "lake") == [envelope_line(1)]
    assert (tmp_path / "staging" / (staged_chunk_name(SYMBOL, STREAM, DAY, "1200.jsonl.gz") + ".ack")).exists()


def test_reimporting_the_same_chunk_is_idempotent(tmp_path):
    cfg = import_cfg(tmp_path)
    lines = [envelope_line(3), envelope_line(1), envelope_line(2)]
    stage_pair(tmp_path, lines=lines)
    run(cfg)
    first = day_lines(tmp_path / "lake")

    # The ack was lost on the VPS: the same chunk is staged again.
    stage_pair(tmp_path, lines=lines)
    result = run(cfg)

    assert result.merged == 1
    assert day_lines(tmp_path / "lake") == first  # nothing added, order stable
    assert (tmp_path / "staging" / (staged_chunk_name(SYMBOL, STREAM, DAY, "1200.jsonl.gz") + ".ack")).exists()


def test_a_crash_mid_merge_leaves_the_previous_day_file_in_place(tmp_path, monkeypatch):
    cfg = import_cfg(tmp_path)
    existing_day(tmp_path, [envelope_line(1)])
    stage_pair(tmp_path, lines=[envelope_line(2)])

    real_replace = os.replace

    def exploding_replace(src, dst):
        if "import-tmp" in str(src):  # the temp is the rename's source
            raise OSError("simulated crash before the rename")
        return real_replace(src, dst)

    monkeypatch.setattr(importer.os, "replace", exploding_replace)
    result = run(cfg)

    assert result.failures == 1
    # The old day file is untouched, the final name never showed a partial
    # merge, and nothing was acked.
    assert day_lines(tmp_path / "lake") == [envelope_line(1)]
    assert not (tmp_path / "staging" / (staged_chunk_name(SYMBOL, STREAM, DAY, "1200.jsonl.gz") + ".ack")).exists()
    staged = sorted(p.name for p in (tmp_path / "staging").glob("BTCUSDT__*"))
    assert staged == [
        staged_chunk_name(SYMBOL, STREAM, DAY, "1200.jsonl.gz"),
        staged_chunk_name(SYMBOL, STREAM, DAY, "1200.jsonl.gz") + ".meta.json",
    ]


# ------------------------------------------------------------------ config


def test_the_loop_runs_passes_until_stopped_and_survives_an_unexpected_failure(tmp_path, monkeypatch):
    cfg = import_cfg(tmp_path)
    stage_pair(tmp_path, lines=[envelope_line(5)])
    stop = threading.Event()
    calls = {"n": 0}

    def exploding_run_pass(cfg):
        calls["n"] += 1
        stop.set()
        raise RuntimeError("unexpected")

    monkeypatch.setattr(importer, "run_pass", exploding_run_pass)
    importer.run_loop(cfg, stop)  # must not raise
    assert calls["n"] == 1
    # the staged pair is untouched by the failed pass; a real pass merges it
    # (covered by the merge tests above)


def test_config_requires_the_lake_dir():
    with pytest.raises(importer.config.ConfigError):
        importer.load({})
    cfg = importer.load({"IMPORT_LAKE_DIR": "/srv/fks-lake/raw/binance/usdm/btc"})
    assert cfg.staging_dir == Path("/srv/fks-staging") and cfg.min_age_seconds == 30
    with pytest.raises(importer.config.ConfigError):
        importer.load({"IMPORT_LAKE_DIR": "/srv/fks-lake/raw/binance/usdm/btc", "IMPORT_MIN_AGE_SECONDS": "-1"})