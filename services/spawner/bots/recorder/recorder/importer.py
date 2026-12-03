"""Imports staged chunks into the oryx lake, then acks them.

Runs on oryx, watching the staging dir the VPS shipper fills. One pass over
every staged `<SYMBOL>__<stream>__<day>__<HHMM>.jsonl.gz`:

  1. Age guard: a pair whose newest file (chunk or meta) is younger than
     IMPORT_MIN_AGE_SECONDS (default 30) is skipped — the upload may still
     be in flight. Skipped pairs are simply still there next pass.
  2. Validate against the meta: the chunk bytes' sha256 and the line count
     must match. On a mismatch, the pair moves to `<staging>/quarantine/`,
     the error is logged, and NO ack is written — a chunk that failed
     validation must not be able to mark its local copy shipped. (The
     shipper re-sends it every pass until an operator looks at the
     quarantine; that repetition is deliberate and visible.)
  3. Merge into the lake: the target is the day file
     `<lake_dir>/<SYMBOL>/<stream>/<day>.jsonl[.gz]` — exactly the layout
     `core.DayWriter` writes (jsonl while the day is open, jsonl.gz once
     closed). Merge = the existing day's lines + the chunk's lines,
     stable-sorted by `recv_ts_ms`, exact-duplicate lines collapsed. The
     result is written to a temp file in the same directory, fsynced, and
     atomically renamed, so a reader never sees a half-merged day file; a
     crash mid-merge leaves the previous day file in place (the temp may
     remain). With no day file yet, the merged chunk lines become it, as a
     `.jsonl.gz` (the closed-day form; the chunk came from a finished
     window).
  4. Ack: only after the merged day file is in place, the empty
     `<staged name>.ack` is written and the staged chunk + meta copies are
     deleted. The VPS shipper collects the ack on its next pass.

Re-importing the same chunk (its ack was lost, say) is safe: the merge runs
again, verbatim duplicates collapse, and the ack is rewritten.

Merge limits, stated honestly: dedup collapses only lines that are
byte-identical. A market event dual-recorded by the two hosts carries two
different `recv_ts_ms` values (each host's receive clock), so both lines
survive the merge — this stage measures and logs the verbatim overlap, and
the `_gaps/` ledgers on both hosts remain the reconciliation record for
what genuinely is the same stretch of market time.

Memory note: a merge holds the whole day's lines in memory. At the measured
profile the worst day (BTCUSDT bookTicker) is ~10 GB uncompressed; if that
becomes a problem the merge can move to an external sort — not load-bearing
today, since chunks arrive at most minutes behind the day they extend.

Run it (deploy-time wiring; the oryx side already runs today):

    python -m recorder.importer            # one pass
    python -m recorder.importer --loop     # pass every IMPORT_INTERVAL_SECONDS

Settings (environment):

  IMPORT_STAGING_DIR       the staging dir to watch (default /srv/fks-staging)
  IMPORT_LAKE_DIR          the lake tree holding <SYMBOL>/<stream>/…, e.g.
                           /srv/fks-lake/raw/binance/usdm/btc (required —
                           one importer per recorder instance's lake tree,
                           mirroring the ring it ships)
  IMPORT_MIN_AGE_SECONDS   skip pairs younger than this (default 30)
  IMPORT_INTERVAL_SECONDS  loop cadence (default 60)
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import signal
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config
from .staging import ack_name_for, parse_staged_chunk_name

log = logging.getLogger("recorder")


@dataclass(frozen=True)
class ImportConfig:
    staging_dir: Path
    lake_dir: Path
    min_age_seconds: int
    interval_seconds: int


def _int(env, name: str, default: str, minimum: int = 0) -> int:
    try:
        value = int(env.get(name, default))
    except ValueError:
        raise config.ConfigError(f"{name} must be a whole number of seconds") from None
    if value < minimum:
        raise config.ConfigError(f"{name} must be at least {minimum}")
    return value


def load(env: dict[str, str] | None = None) -> ImportConfig:
    env = os.environ if env is None else env

    lake_dir = env.get("IMPORT_LAKE_DIR", "").strip()
    if not lake_dir.startswith("/"):
        raise config.ConfigError(
            "IMPORT_LAKE_DIR must be the absolute lake tree holding <SYMBOL>/<stream>/ "
            "(e.g. /srv/fks-lake/raw/binance/usdm/btc)"
        )
    return ImportConfig(
        staging_dir=Path(env.get("IMPORT_STAGING_DIR", "/srv/fks-staging")),
        lake_dir=Path(lake_dir),
        min_age_seconds=_int(env, "IMPORT_MIN_AGE_SECONDS", "30"),
        interval_seconds=_int(env, "IMPORT_INTERVAL_SECONDS", "60", minimum=1),
    )


# ---------------------------------------------------------------------------
# The merge, in the day writer's layout
# ---------------------------------------------------------------------------


def _recv_ts(line: str) -> int:
    """A line's `recv_ts_ms`, the sort key. 0 (first) for a line without
    one — the lake's lines always carry it; this only keeps a malformed
    line from crashing a merge, and it is logged."""
    try:
        return json.loads(line)["recv_ts_ms"]
    except (ValueError, TypeError, KeyError):
        log.warning("day line without recv_ts_ms sorts first: %.80s", line)
        return 0


def merge_lines(existing: list[str], chunk_lines: list[str]) -> tuple[list[str], int]:
    """The merged day: existing lines + chunk lines, stable-sorted by
    recv_ts_ms (existing lines keep their position against a chunk line
    with the same receive time), exact duplicates collapsed. Returns the
    merged lines and how many duplicates were dropped.

    Verbatim duplicates are lines recorded twice by the same host (a
    re-imported chunk, an overlap between chunks). Lines recorded by BOTH
    hosts have different recv_ts_ms and are not duplicates here — see the
    module docstring."""
    combined = existing + chunk_lines  # existing first: stable sort keeps them ahead on ties
    combined.sort(key=_recv_ts)
    merged: list[str] = []
    seen: set[str] = set()
    duplicates = 0
    for line in combined:
        if line in seen:
            duplicates += 1
            continue
        seen.add(line)
        merged.append(line)
    return merged, duplicates


def day_file(lake_dir: Path, symbol: str, stream: str, day: str) -> Path | None:
    """The day file to merge into: the open `.jsonl` if it exists (the
    recorders are writing that day), else the closed `.jsonl.gz`, else
    None. Both forms for one day means the recorder restarted mid-day and
    the earlier part was already gzipped — the open file is the live one,
    so the merge goes there (its earlier half stays in the .jsonl.gz, and
    the day's full data remains the union of both)."""
    open_file = lake_dir / symbol / stream / f"{day}.jsonl"
    closed_file = lake_dir / symbol / stream / f"{day}.jsonl.gz"
    if open_file.exists():
        if closed_file.exists():
            log.warning(
                "%s exists in both open and closed form; merging into the open file",
                open_file,
            )
        return open_file
    if closed_file.exists():
        return closed_file
    return None


def _read_lines(path: Path) -> list[str]:
    """The lines of a day file, either form, newlines stripped."""
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return [line.rstrip("\n") for line in fh]
    return path.read_text(encoding="utf-8").splitlines()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:  # some filesystems refuse directory fsync
        pass
    finally:
        os.close(fd)


def write_day_file(target: Path, lines: list[str]) -> None:
    """The merged day, to a temp file in the target's directory, fsynced,
    then atomically renamed — a reader of the final name never sees a
    partial merge, and a crash mid-write leaves the previous day file in
    place (the temp may remain; the next pass overwrites it)."""
    tmp = target.with_name(target.name + ".import-tmp")
    try:
        if target.suffix == ".gz":
            raw = open(tmp, "wb")
            gz = gzip.GzipFile(fileobj=raw, mode="wb", mtime=0)
            try:
                for line in lines:
                    gz.write((line + "\n").encode("utf-8"))
            finally:
                gz.close()
                raw.flush()
                os.fsync(raw.fileno())
                raw.close()
        else:
            with open(tmp, "w", encoding="utf-8") as fh:
                for line in lines:
                    fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, target)
        _fsync_dir(target.parent)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# One staged pair
# ---------------------------------------------------------------------------


def quarantine_pair(chunk: Path, meta: Path, staging_dir: Path) -> Path:
    """Move a pair that failed validation to `<staging>/quarantine/`, under
    its own names (suffixed on collision). Returns the quarantine dir."""
    quarantine = staging_dir / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)
    for src in (chunk, meta):
        dst = quarantine / src.name
        n = 0
        while dst.exists():
            n += 1
            dst = quarantine / f"{src.name}-{n}"
        os.replace(src, dst)
        log.error("quarantined %s -> %s", src, dst)
    return quarantine


def import_pair(chunk: Path, cfg: ImportConfig) -> str:
    """Validate one staged chunk (+ its meta beside it — `run_pass` checks
    it exists, the age guard needs it), merge it into the lake, ack it, and
    clear it out of staging. Returns what happened: "merged",
    "quarantined", or "skipped" (a name that encodes no ring path). Raises
    only for unexpected conditions; the pass counts those as failures and
    keeps going."""
    staged = parse_staged_chunk_name(chunk.name)
    if staged is None:
        log.warning("staged file %s matches no staged-chunk name; leaving it alone", chunk.name)
        return "skipped"
    meta = Path(str(chunk) + ".meta.json")

    payload = chunk.read_bytes()
    try:
        meta_obj = json.loads(meta.read_text(encoding="utf-8"))
        expected_sha = meta_obj["sha256"]
        expected_rows = meta_obj["row_count"]
    except (ValueError, KeyError, TypeError) as exc:
        log.error("staged meta for %s is unreadable (%r); quarantining the pair", chunk.name, exc)
        quarantine_pair(chunk, meta, cfg.staging_dir)
        return "quarantined"

    problems = []
    actual_sha = hashlib.sha256(payload).hexdigest()
    if actual_sha != expected_sha:
        problems.append(f"sha256 mismatch (meta {expected_sha}, bytes {actual_sha})")
    chunk_lines = None
    try:
        chunk_lines = gzip.decompress(payload).decode("utf-8").splitlines()
    except (OSError, EOFError, zlib.error) as exc:
        problems.append(f"payload is not valid gzip ({exc!r})")
    if chunk_lines is not None and len(chunk_lines) != expected_rows:
        problems.append(f"row_count mismatch (meta {expected_rows}, chunk has {len(chunk_lines)} lines)")
    if problems:
        log.error("staged chunk %s failed validation: %s; quarantining, no ack", chunk.name, "; ".join(problems))
        quarantine_pair(chunk, meta, cfg.staging_dir)
        return "quarantined"

    target = day_file(cfg.lake_dir, staged.symbol, staged.stream, staged.day)
    existing = _read_lines(target) if target is not None else []
    merged, duplicates = merge_lines(existing, chunk_lines)
    if target is None:
        target = cfg.lake_dir / staged.symbol / staged.stream / f"{staged.day}.jsonl.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    write_day_file(target, merged)

    # The ack only now: the day file holds the chunk's lines.
    ack = chunk.with_name(ack_name_for(chunk.name))
    ack.write_text("")
    chunk.unlink()
    meta.unlink()
    log.info(
        "imported %s -> %s: existing=%d chunk_lines=%d verbatim_duplicates=%d added=%d wrote=%d",
        chunk.name, target.name, len(existing), len(chunk_lines), duplicates,
        len(merged) - len(existing), len(merged),
    )
    return "merged"


@dataclass
class PassResult:
    considered: int
    merged: int
    quarantined: int
    skipped_young: int
    failures: int


def run_pass(cfg: ImportConfig, now: Callable[[], float] = time.time) -> PassResult:
    """One pass over the staging dir. Never raises: a per-pair problem is
    that pair's business (quarantine, skip, or a counted failure); the rest
    of the staging dir goes on."""
    result = PassResult(considered=0, merged=0, quarantined=0, skipped_young=0, failures=0)
    if not cfg.staging_dir.is_dir():
        log.info("import pass: no staging dir at %s yet", cfg.staging_dir)
        return result
    for chunk in sorted(cfg.staging_dir.glob("*.jsonl.gz")):
        # `*.jsonl.gz` matches only chunk files: metas end `.meta.json`,
        # acks end `.ack`, rsync's in-flight temps are dotfiles.
        result.considered += 1
        try:
            meta = chunk.with_name(chunk.name + ".meta.json")
            if not meta.exists():
                log.warning("staged chunk %s has no meta beside it; leaving it for the next upload", chunk.name)
                continue
            newest = max(chunk.stat().st_mtime, meta.stat().st_mtime)
            if now() - newest < cfg.min_age_seconds:
                result.skipped_young += 1
                continue  # the upload may still be in flight
            outcome = import_pair(chunk, cfg)
            if outcome == "merged":
                result.merged += 1
            elif outcome == "quarantined":
                result.quarantined += 1
        except Exception:
            result.failures += 1
            log.exception("importing %s failed; the pair stays staged", chunk.name)
    log.info(
        "import pass: considered=%d merged=%d quarantined=%d skipped_young=%d failures=%d",
        result.considered, result.merged, result.quarantined, result.skipped_young, result.failures,
    )
    return result


def run_loop(cfg: ImportConfig, stop: threading.Event) -> None:
    """A pass every interval until `stop` is set. Never raises: a pass
    counts its own per-pair failures, and anything unexpected is logged
    and survived — the loop outlives any single pass."""
    while not stop.is_set():
        try:
            run_pass(cfg)
        except Exception:
            log.exception("import pass failed unexpectedly; continuing")
        stop.wait(cfg.interval_seconds)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        stream=sys.stdout,
    )
    parser = argparse.ArgumentParser(description="Import staged chunks into the lake.")
    parser.add_argument("--loop", action="store_true", help="run a pass every IMPORT_INTERVAL_SECONDS")
    args = parser.parse_args(argv)
    try:
        cfg = load()
    except config.ConfigError as exc:
        log.error("can't start: %s", exc)
        return 2
    if not args.loop:
        return 0 if run_pass(cfg).failures == 0 else 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except ValueError:  # not the main thread (tests)
            pass
    log.info("importer loop: every %ss from %s into %s", cfg.interval_seconds, cfg.staging_dir, cfg.lake_dir)
    run_loop(cfg, stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())