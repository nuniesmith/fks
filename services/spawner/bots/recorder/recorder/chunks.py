"""Chunked write mode: immutable, shippable chunks instead of open day files.

Off by default. With RECORDER_CHUNK_SECONDS > 0 the writer closes an
immutable chunk every N seconds (the Phase 1 plan targets 300) instead of
appending to an open day file, so a later stage can ship finished chunks to
the lake without touching a file that is still being written.

Everything else about the format is the day writer's, unchanged: the same
gzip compression and the same line envelope `{"recv_ts_ms", "stream", "data"}`
per line, so chunks splice into the lake with no re-parsing.

Layout under DATA_DIR, per stream (the plan's ring layout):

  <SYMBOL>/<stream>/<YYYY-MM-DD>/<HHMM>.jsonl.gz     the chunk's lines
  <SYMBOL>/<stream>/<YYYY-MM-DD>/<HHMM>.jsonl.gz.meta.json
  <SYMBOL>/<stream>/<YYYY-MM-DD>/<HHMM>.jsonl.gz.ack  (written by the LATER
                                      ship stage, never by the recorder)

`<HHMM>` is the chunk's start, UTC, aligned to whole RECORDER_CHUNK_SECONDS
since the epoch, so windows never overlap and never share a minute (the
setting is refused below 60 s). If a previous run already closed the chunk
this run's window lands on, the new file gets a `-1`, `-2`, ... suffix rather
than overwriting an immutable chunk; `.ack` and `.meta.json` follow the chunk
file's name either way.

Each chunk is written to `<name>.tmp`, fsynced, and atomically renamed, so a
partial chunk is never visible under its final name. gzip output is
deterministic (mtime 0), so the `sha256` in the meta file can be re-checked
against the bytes at any time.

The meta file records, at the moment the chunk closes:

  stream, symbol                      as the lines' envelope names them
  recv_ts_min / recv_ts_max           ms of the first / last line
  exchange_ts_min / exchange_ts_max   the venue's own event time (`E`, or
                                      `time`), when the payload carries one;
                                      null otherwise (REST snapshots)
  row_count                           lines in the chunk
  sha256                              hex digest of the chunk file's bytes
  gap_seconds_in_chunk                seconds of the stream's connection-group
                                      gap ledger that overlap the chunk's
                                      window, best-effort at close time: a gap
                                      still open at close is counted up to the
                                      window's end, but the ledger's own line
                                      remains the authoritative record

The ack convention belongs to the ship stage: a chunk counts as shipped when
`<chunk>.ack` exists beside it. Nothing here creates acks; `is_shipped` and
`scan_chunks` read the state back for the ship stage and the `/healthz`
endpoint (Step 2 of the plan).

The pruner runs in this process (it already owns the data dir), only in
chunked mode:

  - always: purge shipped chunks whose `.ack` is older than
    RECORDER_CHUNK_ACK_RETENTION_SECONDS (default 7200, the plan's 2 h);
  - at RECORDER_CHUNK_SHIP_DISK_PCT (default 85) percent used on the data
    dir's filesystem: purge every shipped chunk immediately, whatever its
    age;
  - at RECORDER_CHUNK_SHED_DISK_PCT (default 90): additionally shed the
    oldest unshipped chunks, RECORDER_CHUNK_SHED_ORDER streams first
    (default bookTicker, the L2 firehose, then markPrice, then forceOrder,
    with kline/snapshot folders last), until the usage drops below the shed
    watermark or nothing unshipped is left.

Unshipped chunks are shed only at the shed watermark: losing them is the
point of last resort, after everything shippable has already been freed.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("recorder")

# How often the rotator task offers each writer the chance to close an
# elapsed window, and how often the pruner runs. Both are loop cadences, not
# behaviour: a chunk closes when its window ends, not when the rotator wakes.
CHUNK_ROTATE_POLL_SECONDS = 1.0
PRUNE_INTERVAL_SECONDS = 60.0

# A `.tmp` left behind by a crash mid-write is garbage; the pruner removes
# one once it has been untouched this long.
TMP_GARBAGE_SECONDS = 600

# A chunk file's name in a day directory: `1205`, or `1205-1` when a previous
# run already closed that window's chunk. Day files (`2026-12-03.jsonl.gz`)
# never match, so the pruner never touches them.
CHUNK_NAME_RE = re.compile(r"^\d{4}(-\d+)?\.jsonl\.gz$")


def utc_day(ts_ms: int) -> str:
    """The UTC day of a ms timestamp — the day writer's file names and the
    chunk paths' date directory. (Defined here, re-exported by core, so the
    day and chunk layouts can't drift apart.)"""
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


def exchange_ts_of(data) -> int | None:
    """The venue's own event time in a recorded payload, when it has one:
    `E` on the websocket streams (the first item's, for the `@arr` feeds
    whose payload is a bare list), `time` on the REST snapshots. None when
    the payload carries neither, so the meta file never invents a timestamp.
    """
    if isinstance(data, dict):
        for key in ("E", "time"):
            value = data.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    elif isinstance(data, list) and data:
        return exchange_ts_of(data[0])
    return None


def ack_path(chunk: Path) -> Path:
    """Where the ship stage marks a chunk shipped: `<chunk>.ack` beside it."""
    return Path(str(chunk) + ".ack")


def is_shipped(chunk: Path) -> bool:
    """A chunk counts as shipped once its `.ack` exists (the ship stage
    creates it after the chunk has landed in the lake)."""
    return ack_path(chunk).exists()


def chunk_meta_path(chunk: Path) -> Path:
    return Path(str(chunk) + ".meta.json")


def _atomic_write_json(path: Path, obj: dict) -> None:
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, separators=(",", ":")))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _hhmm(window_start_ms: int) -> str:
    return datetime.fromtimestamp(window_start_ms / 1000, tz=timezone.utc).strftime("%H%M")


class ChunkWriter:
    """The chunked counterpart of DayWriter: buffers lines into the window
    they arrive in and closes one immutable gzip chunk per RECORDER_CHUNK_
    SECONDS window, `<HHMM>.jsonl.gz` + `.meta.json` beside it.

    Same surface as DayWriter (write / flush / close / lines_written /
    bytes_written / dir) so the drain, REST and flush paths don't care which
    one they hold. `file_day` writes go to day files unchanged, so the OI
    backfill keeps its behaviour in both modes.

    `clock` returns the current wall time in ms (injected in tests);
    `gap_seconds(start_ms, end_ms)` reports the stream's connection-group gap
    time inside a window (the recorder's gap ledger; 0.0 when absent, as for
    REST snapshots, which no group tracks).
    """

    def __init__(
        self,
        directory: Path,
        symbol: str,
        stream: str,
        chunk_seconds: int,
        gap_seconds: Callable[[int, int], float] | None = None,
        clock: Callable[[], int] = _default_clock_ms,
    ):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.symbol = symbol
        self.stream = stream
        self.window_ms = chunk_seconds * 1000
        self.gap_seconds = gap_seconds or (lambda _start, _end: 0.0)
        self.clock = clock
        self.window_start_ms: int | None = None
        self.path: Path | None = None
        self.fh = None
        self.buffer: list[str] = []
        self.rows = 0
        self.recv_min: int | None = None
        self.recv_max: int | None = None
        self.exchange_min: int | None = None
        self.exchange_max: int | None = None
        self.lines_written = 0
        self.bytes_written = 0

    def write(self, line: str, ts_ms: int, file_day: str | None = None, exchange_ts_ms: int | None = None) -> None:
        self.lines_written += 1
        self.bytes_written += len(line) + 1
        if file_day is not None and file_day != utc_day(ts_ms):
            # The OI backfill's historical rows: day files, exactly as the
            # day writer files them, in either mode.
            with open(self.dir / f"{file_day}.jsonl", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            return
        window = (ts_ms // self.window_ms) * self.window_ms
        if self.window_start_ms is None:
            self._open(window)
        elif window > self.window_start_ms:
            self._finalize()
            self._open(window)
        # A message whose window is already closed (the receive clock can
        # wobble) stays in the open chunk rather than reopening a closed one.
        self.buffer.append(line)
        self.rows += 1
        self.recv_min = ts_ms if self.recv_min is None else min(self.recv_min, ts_ms)
        self.recv_max = ts_ms if self.recv_max is None else max(self.recv_max, ts_ms)
        if exchange_ts_ms is not None:
            self.exchange_min = exchange_ts_ms if self.exchange_min is None else min(self.exchange_min, exchange_ts_ms)
            self.exchange_max = exchange_ts_ms if self.exchange_max is None else max(self.exchange_max, exchange_ts_ms)
        if len(self.buffer) >= 500:
            self.flush()

    def rotate_if_due(self, now_ms: int | None = None) -> None:
        """Close every window that has fully elapsed, so a quiet stream still
        leaves one (possibly empty) chunk per window and the ring stays
        contiguous. Windows nobody recorded in — before the first message,
        or while the recorder was down — are not invented; the gap ledger
        owns those."""
        now = self.clock() if now_ms is None else now_ms
        while self.window_start_ms is not None and now >= self.window_start_ms + self.window_ms:
            nxt = self.window_start_ms + self.window_ms
            self._finalize()
            self._open(nxt)

    def _open(self, window_start_ms: int) -> None:
        self.window_start_ms = window_start_ms
        self.rows = 0
        self.recv_min = self.recv_max = None
        self.exchange_min = self.exchange_max = None
        self.buffer = []
        day_dir = self.dir / utc_day(window_start_ms)
        day_dir.mkdir(parents=True, exist_ok=True)
        stem = _hhmm(window_start_ms)
        final = day_dir / f"{stem}.jsonl.gz"
        n = 0
        while final.exists():  # a previous run already closed this window
            n += 1
            final = day_dir / f"{stem}-{n}.jsonl.gz"
        self.path = final
        self.fh = open(Path(str(final) + ".tmp"), "wb")
        self.gz = gzip.GzipFile(fileobj=self.fh, mode="wb", mtime=0)
        log.info("opened chunk %s", final)

    def flush(self) -> None:
        if self.buffer and self.fh is not None:
            self.gz.write(("\n".join(self.buffer) + "\n").encode("utf-8"))
            self.buffer.clear()

    def _finalize(self) -> None:
        if self.window_start_ms is None:
            return
        window_start = self.window_start_ms
        path = self.path
        self.flush()
        self.gz.close()
        self.fh.flush()
        os.fsync(self.fh.fileno())
        self.fh.close()
        self.fh = None
        tmp = Path(str(path) + ".tmp")
        sha = hashlib.sha256()
        with open(tmp, "rb") as f_in:
            for block in iter(lambda: f_in.read(1024 * 1024), b""):
                sha.update(block)
        os.replace(tmp, path)
        meta = {
            "stream": self.stream,
            "symbol": self.symbol,
            "exchange_ts_min": self.exchange_min,
            "exchange_ts_max": self.exchange_max,
            "recv_ts_min": self.recv_min,
            "recv_ts_max": self.recv_max,
            "row_count": self.rows,
            "sha256": sha.hexdigest(),
            "gap_seconds_in_chunk": round(
                self.gap_seconds(window_start, window_start + self.window_ms), 3
            ),
        }
        _atomic_write_json(chunk_meta_path(path), meta)
        log.info("closed chunk %s: %d rows", path, self.rows)
        self.window_start_ms = None
        self.path = None

    def close(self) -> None:
        """Shut down: the open chunk is finalized even though its window
        hasn't elapsed — it is complete as of now, which is what the meta
        file's recv_max records."""
        if self.window_start_ms is not None:
            self._finalize()


@dataclass(frozen=True)
class ChunkInfo:
    """One chunk on disk, with the ack state the ship stage owns."""

    path: Path
    symbol: str
    stream: str  # the folder name, e.g. bookTicker; the meta file holds the envelope's full stream name
    day: str
    size_bytes: int
    mtime: float
    ack_mtime: float | None

    @property
    def shipped(self) -> bool:
        return self.ack_mtime is not None


def scan_chunks(data_dir: Path) -> list[ChunkInfo]:
    """Every chunk under the data dir, oldest-write first. Only files that
    match the chunk naming (`<HHMM>.jsonl.gz`, optional `-<n>` suffix) count:
    day files from chunk-less runs and the OI backfill's day files share
    these trees and are none of the pruner's business."""
    out: list[ChunkInfo] = []
    if not data_dir.is_dir():
        return out
    for chunk in sorted(data_dir.glob("*/*/*/*.jsonl.gz")):
        if not CHUNK_NAME_RE.match(chunk.name):
            continue
        ack = ack_path(chunk)
        try:
            stat = chunk.stat()
        except OSError:
            continue  # raced with a purge; gone or gone-by-then either way
        try:
            ack_stat = ack.stat()
        except OSError:
            ack_stat = None  # unshipped: no .ack yet
        out.append(
            ChunkInfo(
                path=chunk,
                symbol=chunk.parts[-4],
                stream=chunk.parts[-3],
                day=chunk.parts[-2],
                size_bytes=stat.st_size,
                mtime=stat.st_mtime,
                ack_mtime=ack_stat.st_mtime if ack_stat is not None else None,
            )
        )
    return out


def disk_usage_pct(data_dir: Path) -> float:
    """Percent used on the filesystem holding the data dir."""
    usage = shutil.disk_usage(data_dir)
    return usage.used / usage.total * 100


class Pruner:
    """Frees the ring, in the same process that writes it (chunked mode
    only). See the module docstring for the three rules and their env knobs.
    `disk_pct` and `now` are injected in tests."""

    def __init__(
        self,
        cfg,
        disk_pct: Callable[[], float] | None = None,
        now: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.disk_pct = disk_pct or (lambda: disk_usage_pct(cfg.data_dir))
        self.now = now
        self.last_result: dict | None = None

    def run_once(self) -> dict:
        now = self.now()
        chunks = scan_chunks(self.cfg.data_dir)
        self._sweep_tmp(now)
        purged = 0
        shed = 0
        pct = self.disk_pct()
        if pct >= self.cfg.chunk_shed_disk_pct:
            for c in chunks:
                if c.shipped:
                    self._purge(c)
                    purged += 1
            pct = self.disk_pct()
            if pct >= self.cfg.chunk_shed_disk_pct:
                shed = self._shed(chunks)
        elif pct >= self.cfg.chunk_ship_disk_pct:
            for c in chunks:
                if c.shipped:
                    self._purge(c)
                    purged += 1
        else:
            for c in chunks:
                if c.shipped and now - c.ack_mtime > self.cfg.chunk_ack_retention_seconds:
                    self._purge(c)
                    purged += 1
        self.last_result = {
            "at_s": now,
            "disk_pct": round(self.disk_pct(), 1),
            "purged": purged,
            "shed": shed,
        }
        return self.last_result

    def _shed(self, chunks: list[ChunkInfo]) -> int:
        """Delete unshipped chunks, configured shed order first and oldest
        first within each stream, until the usage is back under the shed
        watermark or nothing unshipped is left."""
        by_stream: dict[str, list[ChunkInfo]] = defaultdict(list)
        for c in chunks:
            if not c.shipped:
                by_stream[c.stream].append(c)
        ordered = [s for s in self.cfg.chunk_shed_order if s in by_stream]
        ordered += sorted(s for s in by_stream if s not in self.cfg.chunk_shed_order)
        shed = 0
        for stream in ordered:
            for c in sorted(by_stream[stream], key=lambda c: c.mtime):
                if self.disk_pct() < self.cfg.chunk_shed_disk_pct:
                    return shed
                log.warning("shedding unshipped chunk %s (disk pressure)", c.path)
                self._purge(c)
                shed += 1
        return shed

    def _purge(self, c: ChunkInfo) -> None:
        for path in (c.path, chunk_meta_path(c.path), ack_path(c.path)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        log.info("purged %s", c.path)

    def _sweep_tmp(self, now: float) -> None:
        for tmp in self.cfg.data_dir.glob("*/*/*/*.tmp"):
            try:
                if now - tmp.stat().st_mtime > TMP_GARBAGE_SECONDS:
                    tmp.unlink()
                    log.info("removed leftover partial write %s", tmp)
            except OSError:
                pass


async def chunk_rotator(writers: list[ChunkWriter], stop) -> None:
    """Gives every writer a once-a-second chance to close an elapsed window,
    so a stream that has gone quiet still leaves its chunks behind."""
    while not stop.is_set():
        for w in writers:
            w.rotate_if_due()
        try:
            await asyncio.wait_for(stop.wait(), timeout=CHUNK_ROTATE_POLL_SECONDS)
        except asyncio.TimeoutError:
            pass


async def prune_task(pruner: Pruner, stop) -> None:
    while not stop.is_set():
        try:
            pruner.run_once()
        except Exception as exc:  # the ring outliving a prune error matters more
            log.warning("pruner failed: %r", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=PRUNE_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass