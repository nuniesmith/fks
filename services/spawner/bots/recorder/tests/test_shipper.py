"""The shipper: selection, the ack round trip, failure-as-buffering.

Every test uses a local directory-copy transport — nothing here (or
anywhere in the recorder suite) invokes ssh, rsync, or a network."""

import json
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from recorder import config, importer, shipper
from recorder.chunks import ChunkWriter, ack_path
from recorder.staging import parse_staged_chunk_name, staged_chunk_name

NOW = 1_000_000.0
W = 300_000  # the plan's 300 s window, in ms
T0 = int(datetime.fromisoformat("2026-12-03T12:00:00").replace(tzinfo=timezone.utc).timestamp() * 1000)


def line(recv_ms: int) -> str:
    return json.dumps(
        {"recv_ts_ms": recv_ms, "stream": "btcusdt@bookTicker", "data": {}},
        separators=(",", ":"),
    )


class LocalTransport:
    """The transport tests substitute: copies into a local staging dir and
    remembers every push, so an assertion can see exactly what was sent."""

    def __init__(self, staging: Path):
        self.staging = staging
        self.staging.mkdir(parents=True, exist_ok=True)
        self.pushed: list[str] = []
        self.removed: list[str] = []

    def push(self, local: Path, remote_name: str) -> None:
        # copy2, not copyfile: rsync -a preserves mtimes, and the
        # importer's age guard reads them.
        shutil.copy2(local, self.staging / remote_name)
        self.pushed.append(remote_name)

    def staged_names(self) -> list[str]:
        return sorted(p.name for p in self.staging.iterdir())

    def remove(self, remote_name: str) -> None:
        (self.staging / remote_name).unlink()
        self.removed.append(remote_name)


class UnreachableTransport:
    """Every operation fails, like an oryx that is down."""

    def push(self, local: Path, remote_name: str) -> None:
        raise shipper.TransportError("ssh: connect timed out")

    def staged_names(self) -> list[str]:
        raise shipper.TransportError("ssh: connect timed out")

    def remove(self, remote_name: str) -> None:
        raise shipper.TransportError("ssh: connect timed out")


def ship_cfg(tmp_path, **env) -> shipper.ShipConfig:
    base = {
        "DATA_DIR": str(tmp_path / "data"),
        "SHIP_TARGET": "oryx",
        "SHIP_STAGING_DIR": str(tmp_path / "staging"),
    }
    base.update(env)
    return shipper.load(base)


def make_chunk(
    data_dir: Path,
    stream="bookTicker",
    day="2026-12-03",
    hhmm="1200",
    age_s=600.0,
    meta={"row_count": 1, "sha256": "deadbeef"},
    acked=False,
) -> Path:
    """One synthetic chunk in the ring, timestamps set against NOW."""
    d = data_dir / "BTCUSDT" / stream / day
    d.mkdir(parents=True, exist_ok=True)
    chunk = d / f"{hhmm}.jsonl.gz"
    chunk.write_bytes(b"chunk bytes")
    if meta is not None:
        Path(str(chunk) + ".meta.json").write_text(json.dumps(meta))
    if acked:
        ack_path(chunk).write_text("")
    stamp = NOW - age_s
    os.utime(chunk, (stamp, stamp))
    if meta is not None:
        os.utime(Path(str(chunk) + ".meta.json"), (stamp, stamp))
    return chunk


def run(cfg, transport, **kwargs):
    return shipper.run_pass(cfg, transport, now=lambda: NOW, **kwargs)


# ---------------------------------------------------------------- the names


def test_a_staged_name_round_trips_through_the_parser():
    name = staged_chunk_name("BTCUSDT", "bookTicker", "2026-12-03", "1200.jsonl.gz")
    staged = parse_staged_chunk_name(name)
    assert staged == ("BTCUSDT", "bookTicker", "2026-12-03", "1200.jsonl.gz")
    assert parse_staged_chunk_name(name + ".meta.json") is None  # a meta is not a chunk
    assert parse_staged_chunk_name(name + ".ack") is None  # nor an ack
    assert parse_staged_chunk_name("2026-12-03.jsonl.gz") is None  # a day file is not one


def test_a_stream_folder_with_an_underscore_still_parses():
    name = staged_chunk_name("BTCUSDT", "odd_stream", "2026-12-03", "1200-1.jsonl.gz")
    assert parse_staged_chunk_name(name).stream == "odd_stream"
    assert parse_staged_chunk_name(name).file_name == "1200-1.jsonl.gz"


# ---------------------------------------------------------------- selection


def test_only_unshipped_old_enough_chunks_with_meta_are_uploaded(tmp_path):
    cfg = ship_cfg(tmp_path)
    tr = LocalTransport(Path(cfg.staging_dir))
    old = make_chunk(cfg.data_dir)  # unshipped, 600 s old: selected
    make_chunk(cfg.data_dir, hhmm="1205", age_s=10)  # too young: not yet
    make_chunk(cfg.data_dir, hhmm="1210", acked=True)  # shipped already
    make_chunk(cfg.data_dir, hhmm="1215", meta=None)  # no meta: not shippable

    result = run(cfg, tr)

    assert result.selected == 2  # old, and the meta-less one (selected, then held back)
    assert result.uploaded == 1
    assert result.no_meta == 1
    assert tr.pushed == [
        staged_chunk_name("BTCUSDT", "bookTicker", "2026-12-03", "1200.jsonl.gz"),
        staged_chunk_name("BTCUSDT", "bookTicker", "2026-12-03", "1200.jsonl.gz") + ".meta.json",
    ]
    assert ack_path(old).exists() is False  # selection never marks anything


def test_an_acked_chunk_is_never_resent(tmp_path):
    cfg = ship_cfg(tmp_path)
    tr = LocalTransport(Path(cfg.staging_dir))
    make_chunk(cfg.data_dir, acked=True)

    result = run(cfg, tr)

    assert result.selected == 0 and result.uploaded == 0 and tr.pushed == []


# ------------------------------------------------------------ the round trip


def real_ring_chunk(tmp_path) -> tuple[Path, bytes]:
    """A genuine chunk (writer, fake clock) with its matching meta."""
    fake = {"now": T0}
    w = ChunkWriter(
        tmp_path / "data" / "BTCUSDT" / "bookTicker",
        symbol="BTCUSDT",
        stream="btcusdt@bookTicker",
        chunk_seconds=300,
        clock=lambda: fake["now"],
    )
    w.write(line(T0 + 1000), T0 + 1000)
    w.write(line(T0 + 2000), T0 + 2000)
    fake["now"] = T0 + W
    w.rotate_if_due()
    chunk = tmp_path / "data" / "BTCUSDT" / "bookTicker" / "2026-12-03" / "1200.jsonl.gz"
    os.utime(chunk, (NOW - 600, NOW - 600))
    os.utime(Path(str(chunk) + ".meta.json"), (NOW - 600, NOW - 600))
    return chunk, chunk.read_bytes()


def import_cfg(tmp_path) -> importer.ImportConfig:
    return importer.ImportConfig(
        staging_dir=tmp_path / "staging",
        lake_dir=tmp_path / "lake",
        min_age_seconds=0,  # the test clock is the files' clock
        interval_seconds=60,
    )


def test_the_ack_round_trip_marks_the_local_chunk_shipped(tmp_path):
    cfg = ship_cfg(tmp_path)
    tr = LocalTransport(Path(cfg.staging_dir))
    chunk, payload = real_ring_chunk(tmp_path)
    assert not ack_path(chunk).exists()

    shipper.run_pass(cfg, tr, now=lambda: NOW)  # uploads chunk + meta
    imported = importer.run_pass(import_cfg(tmp_path), now=lambda: NOW)  # oryx side
    assert imported.merged == 1
    staged_ack = tr.staging / (staged_chunk_name("BTCUSDT", "bookTicker", "2026-12-03", "1200.jsonl.gz") + ".ack")
    assert staged_ack.exists() and staged_ack.read_text() == ""
    assert not (tr.staging / "BTCUSDT__bookTicker__2026-12-03__1200.jsonl.gz").exists()

    result = shipper.run_pass(cfg, tr, now=lambda: NOW)  # collects the ack
    assert result.acks == 1
    assert ack_path(chunk).exists()  # the pruner now owns this chunk
    assert staged_ack.exists() is False  # staging is clean

    pushed_after_two = len(tr.pushed)
    third = shipper.run_pass(cfg, tr, now=lambda: NOW)  # nothing left to do
    assert third.uploaded == 0 and third.acks == 0
    assert len(tr.pushed) == pushed_after_two  # acked chunks are never resent


def test_an_ack_for_a_chunk_already_purged_is_cleaned_out_of_staging(tmp_path):
    cfg = ship_cfg(tmp_path)
    tr = LocalTransport(Path(cfg.staging_dir))
    name = staged_chunk_name("BTCUSDT", "bookTicker", "2026-12-03", "1200.jsonl.gz")
    (tr.staging / (name + ".ack")).write_text("")

    result = run(cfg, tr)

    assert result.acks == 0
    assert tr.staged_names() == []  # removed, nothing invented locally


# ------------------------------------------------------------------ failure


def test_the_loop_runs_passes_until_stopped_and_survives_an_unexpected_failure(tmp_path):
    cfg = ship_cfg(tmp_path)
    make_chunk(cfg.data_dir)
    stop = threading.Event()
    calls = {"push": 0}

    class Boom:
        """Fails unexpectedly on the first push, then ends the loop — the
        loop must log it, keep going, and return cleanly."""

        def push(self, local, remote_name):
            calls["push"] += 1
            stop.set()
            raise RuntimeError("unexpected")

        def staged_names(self):
            return []

        def remove(self, remote_name):
            pass

    shipper.run_loop(cfg, Boom(), stop)  # must not raise
    assert calls["push"] == 1


def test_an_unreachable_target_ends_the_pass_without_raising(tmp_path):
    cfg = ship_cfg(tmp_path)
    make_chunk(cfg.data_dir)

    result = shipper.run_pass(cfg, UnreachableTransport(), now=lambda: NOW)

    assert result.selected == 1 and result.uploaded == 0
    assert result.failures >= 1  # logged, buffered, retried next pass


def test_a_one_shot_pass_exits_1_when_something_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SHIP_TARGET", "oryx")
    monkeypatch.setenv("SHIP_STAGING_DIR", str(tmp_path / "staging"))
    make_chunk(tmp_path / "data")
    exit_code = shipper.main([], transport_factory=lambda cfg: UnreachableTransport())
    assert exit_code == 1

    # and an empty ring ships nothing, failing nothing: exit 0
    exit_code = shipper.main([], transport_factory=lambda cfg: LocalTransport(tmp_path / "staging2"))
    assert exit_code == 0


# ------------------------------------------------------------------ config


def test_config_requires_a_target(tmp_path):
    with pytest.raises(config.ConfigError):
        shipper.load({"DATA_DIR": str(tmp_path)})
    with pytest.raises(config.ConfigError):  # a relative staging dir is meaningless over ssh
        shipper.load({"SHIP_TARGET": "oryx", "SHIP_STAGING_DIR": "staging"})
    with pytest.raises(config.ConfigError):
        shipper.load({"SHIP_TARGET": "oryx", "SHIP_INTERVAL_SECONDS": "0"})


def test_config_defaults_and_key_path(tmp_path):
    cfg = shipper.load({"SHIP_TARGET": "jordan@oryx", "SHIP_SSH_KEY": "/keys/id_ed25519"})
    assert cfg.staging_dir == "/srv/fks-staging"
    assert cfg.min_age_seconds == 60 and cfg.interval_seconds == 300
    assert cfg.ssh_key == Path("/keys/id_ed25519")  # a path; never read, never printed
    assert cfg.command_timeout_seconds == 120