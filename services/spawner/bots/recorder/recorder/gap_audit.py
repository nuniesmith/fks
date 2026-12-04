"""The gap auditor: trust the data, not the ledger.

The recorder's `_gaps/` ledger (core.GapLedger) admits the outages its own
connections noticed. This tool is the independent checker: it scans what
actually landed in the lake and reconciles the two. A hole the data shows but
no ledger entry covers is the interesting kind — data lost without the
recorder ever knowing.

One pass over a lake tree (the day writer's layout: `<SYMBOL>/<stream>/
YYYY-MM-DD.jsonl[.gz]`, the importer's `IMPORT_LAKE_DIR` — a recorder
instance's DATA_DIR, e.g. `/srv/fks-lake/raw/binance/usdm/btc`):

  - **Kline-type streams** (a `kline…` folder, or a payload shaped like a
    candle): the set of candle buckets present is reconstructed from the
    payloads' own timestamps (`data.k.t`), bucketed at the candle's own
    interval from `data.k.i` (default 1 minute — the spec's 1m case; a 1h
    stream would otherwise report its own 59 silent minutes per hour as
    holes). Each maximal run of missing buckets between two present ones is
    a hole.
  - **High-frequency streams** (bookTicker, markPrice, trades — everything
    not classified otherwise): scanning `recv_ts_ms` in file order, every
    stretch between consecutive lines more than the threshold apart (default
    60 s) is a hole.
  - **Snapshot/poll-type streams** (the `snapshots` folder): the recorder's
    REST cadence (RECORDER_REST_SECONDS, default 300 s); an interval beyond
    twice the cadence is a hole.
  - **Sporadic streams** (`forceOrder`): NOT scanned. A quiet market is legal
    silence — the recorder itself never counts forceOrder silence as a gap
    (core.is_sporadic) — so scanning it as high-frequency would file every
    quiet spell as a hole. The summary names every stream and how it was
    treated; a stream type that fits nothing is treated as high-frequency
    and said so there.

Each hole is reconciled with the tree's `_gaps/` ledger (per UTC day, the
adjacent days' files checked too, since an entry can span midnight): a hole
any entry overlaps is `explained: true`; one nothing covers is
`explained: false` — the unexplained holes are the point of the tool.
Ledger entries that cover no hole are counted as ledger noise and produce no
records. The ledger is per connection group while the lake is per stream,
and the mapping between them lives in the recorder's config, not in the
lake — so any entry covering a hole explains it, and the pass reports the
ledger's account and the data's side by side for the operator to judge.

The pass is strictly read-only against the lake's data: it only reads. Its
single write is the output ledger (default
`<lake_dir>/_quality/data_quality_gaps.jsonl`, overridable — pointing it
outside the lake keeps the lake tree untouched entirely): one JSON line per
hole, `{symbol, stream, day, start_ts_ms, end_ts_ms, seconds, source:
"data-scan", explained}`. Holes are data, not a crash: a completed pass
exits 0 even when holes were found. Exit 1 when some day file could not be
read (the pass ran, but not completely); 2 when it could not run at all
(bad settings, no lake dir).

Run it:

    python -m recorder.gap_audit            # one pass
    python -m recorder.gap_audit --help     # the settings below as flags

Settings (environment; CLI flags override):

  GAP_AUDIT_LAKE_DIR                the lake tree to audit, holding
                                    <SYMBOL>/<stream>/ (required)
  GAP_AUDIT_OUTPUT                  the output ledger (default
                                    <lake_dir>/_quality/data_quality_gaps.jsonl)
  GAP_AUDIT_HF_THRESHOLD_SECONDS    high-frequency hole threshold (default 60)
  GAP_AUDIT_SNAPSHOT_CADENCE_SECONDS  the snapshots stream's expected cadence
                                    (default 300, the recorder's REST default);
                                    holes beyond twice this

Designed to run on oryx against the lake, and later against a node's ring
before shipping — a ring kept in the day-file layout (chunked mode off) is
the same tree shape. A chunked-mode ring stores `<day>/<HHMM>.jsonl.gz`
windows instead of day files and is not this tool's input; audit it in the
lake, once the importer has merged it.

Memory note: nothing is held per line — the high-frequency and snapshot
scans keep only the previous receive time, the kline scan only the bucket
set (at most one entry per bucket of the day). A full BTCUSDT bookTicker
day (~10 GB uncompressed) streams through in a single decompression.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

log = logging.getLogger("recorder")

# A day file in either form, directly under a stream folder. Chunk names
# (`<HHMM>.jsonl.gz`), metas, acks and importer temps never match.
DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl(\.gz)?$")

DEFAULT_HF_THRESHOLD_SECONDS = 60
# The recorder's REST snapshot cadence (RECORDER_REST_SECONDS's default);
# holes beyond twice the cadence are reported.
DEFAULT_SNAPSHOT_CADENCE_SECONDS = 300
# The spec's kline bucket, used when a payload declares no interval of its own.
DEFAULT_KLINE_BUCKET_MS = 60_000

KIND_KLINE = "kline"
KIND_HIGH_FREQUENCY = "high-frequency"
KIND_SNAPSHOT = "snapshot"
KIND_SPORADIC = "sporadic"

INTERVAL_MS = {"s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
_INTERVAL_RE = re.compile(r"^(\d+)([smhd])$")


class AuditError(ValueError):
    """A setting the auditor can't run with; the message says which."""


@dataclass(frozen=True)
class AuditConfig:
    lake_dir: Path
    output: Path
    hf_threshold_ms: int
    snapshot_threshold_ms: int  # twice the expected snapshot cadence


def load(env: dict[str, str] | None = None) -> AuditConfig:
    env = os.environ if env is None else env

    def seconds(name: str, default: str) -> int:
        try:
            value = int(env.get(name, default))
        except ValueError:
            raise AuditError(f"{name} must be a whole number of seconds") from None
        if value <= 0:
            raise AuditError(f"{name} must be above 0")
        return value

    lake_dir = env.get("GAP_AUDIT_LAKE_DIR", "").strip()
    if not lake_dir.startswith("/"):
        raise AuditError(
            "GAP_AUDIT_LAKE_DIR must be the absolute lake tree holding "
            "<SYMBOL>/<stream>/ (e.g. /srv/fks-lake/raw/binance/usdm/btc)"
        )
    hf_s = seconds("GAP_AUDIT_HF_THRESHOLD_SECONDS", str(DEFAULT_HF_THRESHOLD_SECONDS))
    cadence_s = seconds(
        "GAP_AUDIT_SNAPSHOT_CADENCE_SECONDS", str(DEFAULT_SNAPSHOT_CADENCE_SECONDS)
    )
    lake = Path(lake_dir)
    output = env.get("GAP_AUDIT_OUTPUT", "").strip() or str(
        lake / "_quality" / "data_quality_gaps.jsonl"
    )
    return AuditConfig(
        lake_dir=lake,
        output=Path(output),
        hf_threshold_ms=hf_s * 1000,
        snapshot_threshold_ms=2 * cadence_s * 1000,
    )


# ---------------------------------------------------------------------------
# Line parsing and stream classification
# ---------------------------------------------------------------------------


def parse_line(line: str) -> tuple[int, dict] | None:
    """`(recv_ts_ms, data)` from a lake line, or None when unusable."""
    try:
        obj = json.loads(line)
        return int(obj["recv_ts_ms"]), obj.get("data")
    except (ValueError, TypeError, KeyError):
        return None


def candle_ts_of(data) -> int | None:
    """The candle's open time in a Binance kline payload (`data.k.t`)."""
    if not isinstance(data, dict):
        return None
    k = data.get("k")
    if isinstance(k, dict) and isinstance(k.get("t"), int):
        return k["t"]
    return None


def candle_interval_ms_of(data) -> int | None:
    """The candle interval a payload declares (`data.k.i`, e.g. "1m")."""
    if not isinstance(data, dict):
        return None
    k = data.get("k")
    raw = k.get("i") if isinstance(k, dict) else None
    if not isinstance(raw, str):
        return None
    match = _INTERVAL_RE.match(raw.strip())
    if match is None:
        return None
    return int(match.group(1)) * INTERVAL_MS[match.group(2)]


def peek_kind(path: Path, lines: int = 5) -> str | None:
    """What the file's first parseable payloads say about the stream's kind
    (`kline`, or None when they say nothing). Reads only the first few
    lines, so this stays cheap even on a gzipped day."""
    opener = gzip.open if path.name.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
            for index, line in enumerate(fh):
                if index >= lines:
                    break
                parsed = parse_line(line.rstrip("\n"))
                if parsed is not None and candle_ts_of(parsed[1]) is not None:
                    return KIND_KLINE
    except (OSError, EOFError):
        return None
    return None


def classify_stream(stream_name: str, sample_file: Path | None) -> str:
    """How this stream's holes are looked for (see the module docstring).
    The folder name decides where the recorder's conventions do (forceOrder's
    silence is legal, snapshots poll, klines bucket); otherwise the first
    payloads decide, and anything still unknown is treated as
    high-frequency — the summary says so for every stream."""
    if "forceOrder" in stream_name:
        return KIND_SPORADIC
    if stream_name == "snapshots":
        return KIND_SNAPSHOT
    if "kline" in stream_name.lower():
        return KIND_KLINE
    if sample_file is not None and peek_kind(sample_file) == KIND_KLINE:
        return KIND_KLINE
    return KIND_HIGH_FREQUENCY


# ---------------------------------------------------------------------------
# Day scanning
# ---------------------------------------------------------------------------


class FileUnreadable(Exception):
    def __init__(self, path: Path, cause):
        super().__init__(f"{path}: {cause!r}")
        self.path = path


def _iter_file_lines(path: Path):
    """`(lineno, line)` per line of a day file, either form."""
    opener = gzip.open if path.name.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
            for lineno, line in enumerate(fh, 1):
                yield lineno, line.rstrip("\n")
    except (OSError, EOFError) as exc:
        raise FileUnreadable(path, exc) from exc


@dataclass
class DayScan:
    """What one day's scan found: its holes as `(start_ts_ms, end_ts_ms)`
    runs, the lines used, and the malformed ones (counted, never fatal)."""

    holes: list[tuple[int, int]] = field(default_factory=list)
    lines: int = 0
    malformed: int = 0


def scan_day(files: list[Path], kind: str, cfg: AuditConfig) -> DayScan:
    """One day's holes, per the stream kind. A hole runs from the last data
    before it to the first data after — nothing is invented before the day's
    first line or after its last (the ledger owns those stretches). A day
    present in both forms (the closed `.jsonl.gz` of a restart split day and
    the open `.jsonl`) is scanned as one, closed first, so a silence
    spanning the two is found."""
    scan = DayScan()
    threshold = cfg.snapshot_threshold_ms if kind == KIND_SNAPSHOT else cfg.hf_threshold_ms
    previous: int | None = None
    buckets: set[int] = set()
    bucket_ms: int | None = None
    for path in files:
        for _lineno, line in _iter_file_lines(path):
            parsed = parse_line(line)
            if parsed is None:
                scan.malformed += 1
                continue
            recv_ts, data = parsed
            if kind == KIND_KLINE:
                open_ts = candle_ts_of(data)
                if open_ts is None:
                    scan.malformed += 1
                    continue
                if bucket_ms is None:
                    bucket_ms = candle_interval_ms_of(data) or DEFAULT_KLINE_BUCKET_MS
                buckets.add(open_ts // bucket_ms)
            else:
                if previous is not None and recv_ts - previous > threshold:
                    scan.holes.append((previous, recv_ts))
                previous = recv_ts
            scan.lines += 1
    if kind == KIND_KLINE and bucket_ms is not None:
        keys = sorted(buckets)
        scan.holes = [
            ((first + 1) * bucket_ms, second * bucket_ms)
            for first, second in zip(keys, keys[1:])
            if second - first > 1
        ]
    return scan


# ---------------------------------------------------------------------------
# The ledger, and reconciliation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerEntry:
    start_ms: int
    end_ms: int
    reason: str
    group: str


def _shift_day(day: str, days: int) -> str:
    dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (dt + timedelta(days=days)).strftime("%Y-%m-%d")


def load_ledger(
    lake_dir: Path, day: str, cache: dict[str, list[LedgerEntry]], malformed: list[int]
) -> list[LedgerEntry]:
    """The tree's `_gaps/` entries that can overlap this day's holes: the
    day's own file plus the adjacent ones, since an entry's file is named
    for where it starts but an entry can reach into the next day. Each file
    is read once per pass; malformed ledger lines are counted, never fatal."""
    entries: list[LedgerEntry] = []
    for offset in (-1, 0, 1):
        name = f"{_shift_day(day, offset)}.jsonl"
        if name in cache:
            entries.extend(cache[name])
            continue
        loaded: list[LedgerEntry] = []
        path = lake_dir / "_gaps" / name
        if path.is_file():
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            obj = json.loads(line)
                            loaded.append(
                                LedgerEntry(
                                    start_ms=int(obj["start_ms"]),
                                    end_ms=int(obj["end_ms"]),
                                    reason=str(obj.get("reason", "")),
                                    group=str(obj.get("group", "")),
                                )
                            )
                        except (ValueError, TypeError, KeyError):
                            malformed[0] += 1
            except OSError as exc:
                raise FileUnreadable(path, exc) from exc
        cache[name] = loaded
        entries.extend(loaded)
    return entries


def covers(entry: LedgerEntry, start_ms: int, end_ms: int) -> bool:
    """Whether a ledger entry overlaps a hole — any overlap explains it,
    however partial (the ledger's clocks and the data's can't be expected to
    agree to the second)."""
    return entry.start_ms < end_ms and entry.end_ms > start_ms


# ---------------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hole:
    symbol: str
    stream: str
    day: str
    start_ts_ms: int
    end_ts_ms: int

    @property
    def seconds(self) -> float:
        return round((self.end_ts_ms - self.start_ts_ms) / 1000, 3)

    def record(self, explained: bool) -> dict:
        return {
            "symbol": self.symbol,
            "stream": self.stream,
            "day": self.day,
            "start_ts_ms": self.start_ts_ms,
            "end_ts_ms": self.end_ts_ms,
            "seconds": self.seconds,
            "source": "data-scan",
            "explained": explained,
        }


@dataclass
class AuditResult:
    days_scanned: int = 0
    day_files_scanned: int = 0
    lines_scanned: int = 0
    holes: int = 0
    hole_seconds: float = 0.0
    unexplained_holes: int = 0
    unexplained_seconds: float = 0.0
    ledger_entries: int = 0
    ledger_noise: int = 0
    malformed_lines: int = 0
    ledger_malformed_lines: int = 0
    failures: int = 0
    # stream folder -> how it was treated (sporadic ones: not scanned)
    streams: dict[str, str] = field(default_factory=dict)
    records: list[dict] = field(default_factory=list)

    def summary_line(self) -> str:
        return (
            "gap audit: days=%d holes=%d hole_seconds=%.1f "
            "unexplained=%d unexplained_seconds=%.1f ledger_entries=%d "
            "ledger_noise=%d malformed_lines=%d (%d ledger) failures=%d"
            % (
                self.days_scanned,
                self.holes,
                self.hole_seconds,
                self.unexplained_holes,
                self.unexplained_seconds,
                self.ledger_entries,
                self.ledger_noise,
                self.malformed_lines,
                self.ledger_malformed_lines,
                self.failures,
            )
        )


def discover_days(lake_dir: Path):
    """Every `(symbol, stream, day, files)` the tree holds, in stable order.
    Symbol folders are recorder symbols (`config.SYMBOL_RE`, which also
    admits the market-wide `ALL` and excludes `_gaps`/`_state`/`_quality`);
    day files sit directly in each stream folder."""
    for symbol_dir in sorted(p for p in lake_dir.iterdir() if p.is_dir()):
        if not config.SYMBOL_RE.match(symbol_dir.name):
            continue
        for stream_dir in sorted(p for p in symbol_dir.iterdir() if p.is_dir()):
            days: dict[str, list[Path]] = {}
            for entry in sorted(stream_dir.iterdir()):
                match = DAY_FILE_RE.match(entry.name)
                if match and entry.is_file():
                    days.setdefault(match.group(1), []).append(entry)
            for day in sorted(days):
                # A day in both forms: the closed (.gz) half first — it holds
                # the earlier part of the day, and scan_day wants file order
                # to be receive order across the two.
                files = sorted(days[day], key=lambda p: (not p.name.endswith(".gz"), p.name))
                yield symbol_dir.name, stream_dir.name, day, files


def write_output(path: Path, records: list[dict]) -> None:
    """The hole records, one JSON line each — to a temp file beside the
    target, then atomically renamed, so a reader never sees a partial pass.
    Creating the output's parent directory is the one write the auditor
    makes outside its own temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def run_pass(cfg: AuditConfig) -> AuditResult:
    """One pass over the lake. A per-file problem is that file's business
    (counted as a failure, logged, the rest goes on); only an unusable lake
    dir raises. Holes are data, not a crash: the pass completes and exits 0
    with holes in the output."""
    if not cfg.lake_dir.is_dir():
        raise AuditError(f"no lake dir at {cfg.lake_dir}")
    result = AuditResult()
    ledger_malformed: list[int] = [0]
    ledger_cache: dict[str, list[LedgerEntry]] = {}
    seen_entries: set[int] = set()  # ids: a cached file re-read must not count twice
    holes: list[Hole] = []
    entries: list[LedgerEntry] = []

    for symbol, stream, day, files in discover_days(cfg.lake_dir):
        kind = classify_stream(stream, files[0])
        result.streams[stream] = kind
        if kind == KIND_SPORADIC:
            result.streams[stream] = f"{KIND_SPORADIC} (not scanned)"
            continue
        try:
            scan = scan_day(files, kind, cfg)
        except FileUnreadable as exc:
            result.failures += 1
            log.error("could not read %s (%r); the pass continues without it", exc.path, exc)
            continue
        try:
            day_entries = load_ledger(cfg.lake_dir, day, ledger_cache, ledger_malformed)
        except FileUnreadable as exc:
            # A ledger file that can't be read never hides the data's holes:
            # the scan stands, its holes just go unexplained.
            result.failures += 1
            log.error("could not read %s (%r); %s/%s/%s's holes go unexplained", exc.path, exc, symbol, stream, day)
            day_entries = []
        result.days_scanned += 1
        result.day_files_scanned += len(files)
        result.lines_scanned += scan.lines
        result.malformed_lines += scan.malformed
        for entry in day_entries:
            if id(entry) not in seen_entries:
                seen_entries.add(id(entry))
                entries.append(entry)
        for start_ms, end_ms in scan.holes:
            holes.append(Hole(symbol, stream, day, start_ms, end_ms))

    # Reconcile once every hole is known: a ledger entry explains any hole it
    # overlaps, whatever stream or group; what covers nothing is noise.
    for hole in holes:
        explained = any(covers(e, hole.start_ts_ms, hole.end_ts_ms) for e in entries)
        result.records.append(hole.record(explained))
        result.holes += 1
        result.hole_seconds += hole.seconds
        if explained:
            continue
        result.unexplained_holes += 1
        result.unexplained_seconds += hole.seconds
    result.ledger_entries = len(entries)
    result.ledger_malformed_lines = ledger_malformed[0]
    result.ledger_noise = sum(
        1 for e in entries if not any(covers(e, h.start_ts_ms, h.end_ts_ms) for h in holes)
    )

    write_output(cfg.output, result.records)
    for stream, kind in sorted(result.streams.items()):
        log.info("stream %s: %s", stream, kind)
    log.info("wrote %d hole records to %s", len(result.records), cfg.output)
    log.info(result.summary_line())
    return result


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        stream=sys.stdout,
    )
    parser = argparse.ArgumentParser(description="Audit the lake for data gaps.")
    parser.add_argument(
        "--lake-dir",
        default=os.environ.get("GAP_AUDIT_LAKE_DIR"),
        help="the lake tree holding <SYMBOL>/<stream>/ (env GAP_AUDIT_LAKE_DIR)",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("GAP_AUDIT_OUTPUT"),
        help="the output ledger path (env GAP_AUDIT_OUTPUT; default "
        "<lake_dir>/_quality/data_quality_gaps.jsonl)",
    )
    parser.add_argument(
        "--hf-threshold-seconds",
        type=int,
        default=None,
        help="high-frequency hole threshold (env GAP_AUDIT_HF_THRESHOLD_SECONDS, default 60)",
    )
    parser.add_argument(
        "--snapshot-cadence-seconds",
        type=int,
        default=None,
        help="the snapshots stream's expected cadence "
        "(env GAP_AUDIT_SNAPSHOT_CADENCE_SECONDS, default 300)",
    )
    args = parser.parse_args(argv)

    env: dict[str, str] = {}
    if args.lake_dir:
        env["GAP_AUDIT_LAKE_DIR"] = args.lake_dir
    if args.output:
        env["GAP_AUDIT_OUTPUT"] = args.output
    if args.hf_threshold_seconds is not None:
        env["GAP_AUDIT_HF_THRESHOLD_SECONDS"] = str(args.hf_threshold_seconds)
    if args.snapshot_cadence_seconds is not None:
        env["GAP_AUDIT_SNAPSHOT_CADENCE_SECONDS"] = str(args.snapshot_cadence_seconds)
    try:
        cfg = load({**os.environ, **env})
    except AuditError as exc:
        log.error("can't start: %s", exc)
        return 2
    try:
        result = run_pass(cfg)
    except AuditError as exc:
        log.error("audit pass could not run: %s", exc)
        return 2
    except FileUnreadable as exc:
        log.error("audit pass could not run: %r", exc)
        return 2
    except OSError as exc:
        log.error("audit pass could not deliver its output: %r", exc)
        return 1
    return 0 if result.failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())