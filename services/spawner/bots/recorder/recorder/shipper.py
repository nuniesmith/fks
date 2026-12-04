"""Ships closed chunks from the VPS ring to the oryx staging dir.

The continuity transport (Stage 3 of the plan): the VPS ring is a buffer,
oryx's lake is the archive. One pass:

  1. Scan the ring (`chunks.scan_chunks`) and select chunks that are
     unshipped (no `.ack`), closed at least SHIP_MIN_AGE_SECONDS ago (by
     mtime, default 60 — a chunk's window may still be receiving), and have
     their `.meta.json` (the importer validates against it; a chunk without
     one would only be quarantined on arrival).
  2. Upload each selected chunk and its meta to the staging dir, under the
     flat staged name (staging.py).
  3. Collect acks: for every `<staged name>.ack` in the staging dir whose
     chunk exists locally, touch the local `<chunk>.ack` — from then on the
     Stage 1 pruner owns the chunk's retention — and remove the ack from
     staging. This shipper never deletes a local chunk. An ack whose chunk
     is already gone (the previous pass placed the ack and died before
     removing it from staging) is simply cleaned out of staging.
  4. Log the pass: selected, uploaded, acks collected, failures.

Failure is a normal condition, not an error: oryx unreachable, rsync
dropped, a partial pass — the node buffers, the next pass retries
everything unshipped. A pass never raises for a transport problem; it logs
and ends. In loop mode the exit code is always 0; a one-shot pass exits 1
when something failed, so a cron wrapper can alert.

Transport is behind `Transport`: the production transport is rsync over ssh
(`RsyncTransport`, configured by SHIP_TARGET / SHIP_SSH_KEY); tests and
local rehearsal substitute a transport that copies into a local directory.
Tests never invoke ssh or rsync.

Run it (deploy-time wiring; the node itself is provisioned later — see the
README's continuity section):

    python -m recorder.shipper           # one pass
    python -m recorder.shipper --loop    # pass every SHIP_INTERVAL_SECONDS

Settings (environment):

  SHIP_TARGET                  [user@]host to ship to (rsync over ssh)
  SHIP_SSH_KEY                 optional private-key path, passed to ssh -i
  SHIP_STAGING_DIR             remote staging dir (default /srv/fks-staging)
  SHIP_MIN_AGE_SECONDS         select chunks closed at least this long ago
                               (default 60)
  SHIP_INTERVAL_SECONDS        loop cadence (default 300)
  SHIP_COMMAND_TIMEOUT_SECONDS per-command timeout (default 120); an
                               unreachable host must not hang the pass
  DATA_DIR                     the ring, as the recorder uses it

SSH key paths are configuration, never key material: nothing here reads or
prints a key's contents.
"""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config
from .chunks import ChunkInfo, ack_path, chunk_meta_path, scan_chunks
from .staging import parse_staged_chunk_name, staged_chunk_name

log = logging.getLogger("recorder")


class TransportError(RuntimeError):
    """A transport operation failed (unreachable host, rsync error, ssh
    refused). The pass treats it as the normal buffered condition."""


class Transport:
    """The boundary the outside world crosses. Substituted in tests with a
    transport that copies into a local directory — no test ever runs ssh,
    rsync, or touches a network."""

    def push(self, local: Path, remote_name: str) -> None:
        raise NotImplementedError

    def staged_names(self) -> list[str]:
        raise NotImplementedError

    def remove(self, remote_name: str) -> None:
        raise NotImplementedError


@dataclass(frozen=True)
class ShipConfig:
    data_dir: Path
    target: str
    staging_dir: str
    ssh_key: Path | None
    min_age_seconds: int
    interval_seconds: int
    command_timeout_seconds: int


def _int(env, name: str, default: str, minimum: int = 0) -> int:
    try:
        value = int(env.get(name, default))
    except ValueError:
        raise config.ConfigError(f"{name} must be a whole number of seconds") from None
    if value < minimum:
        raise config.ConfigError(f"{name} must be at least {minimum}")
    return value


def load(env: dict[str, str] | None = None) -> ShipConfig:
    """The shipper's settings from the environment (same mechanism as the
    recorder's `config.load`, without its recorder-only requirements — the
    shipper runs beside the recorder, not as it)."""
    env = os.environ if env is None else env

    target = env.get("SHIP_TARGET", "").strip()
    if not target or any(c.isspace() for c in target):
        raise config.ConfigError("SHIP_TARGET must be an ssh destination like user@host")
    staging_dir = env.get("SHIP_STAGING_DIR", "/srv/fks-staging").strip()
    if not staging_dir.startswith("/"):
        raise config.ConfigError("SHIP_STAGING_DIR must be an absolute path on the target host")

    key = env.get("SHIP_SSH_KEY", "").strip() or None
    return ShipConfig(
        data_dir=Path(env.get("DATA_DIR", "/data")),
        target=target,
        staging_dir=staging_dir,
        ssh_key=Path(key) if key else None,
        min_age_seconds=_int(env, "SHIP_MIN_AGE_SECONDS", "60"),
        interval_seconds=_int(env, "SHIP_INTERVAL_SECONDS", "300", minimum=1),
        command_timeout_seconds=_int(env, "SHIP_COMMAND_TIMEOUT_SECONDS", "120", minimum=1),
    )


def _ssh_command_parts(key: Path | None) -> list[str]:
    parts = ["ssh", "-o", "BatchMode=yes"]
    if key is not None:
        parts += ["-i", str(key)]
    return parts


class RsyncTransport(Transport):
    """rsync over ssh: `push` is one rsync of one file into the staging
    dir; listing and removing acks go through single ssh commands. Every
    command has a timeout, so an unreachable host ends the pass instead of
    hanging it."""

    def __init__(self, cfg: ShipConfig):
        self.cfg = cfg

    def _run(self, cmd: list[str]) -> str:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.cfg.command_timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportError(f"command timed out after {exc.timeout}s") from None
        except OSError as exc:  # no ssh/rsync on PATH, etc. — same as unreachable
            raise TransportError(f"could not run {cmd[0]}: {exc}") from None
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip().splitlines()[-3:]
            raise TransportError(
                f"{' '.join(cmd[:2])}… exited {proc.returncode}: {' | '.join(detail)}"
            )
        return proc.stdout

    def push(self, local: Path, remote_name: str) -> None:
        ssh = shlex.join(_ssh_command_parts(self.cfg.ssh_key))
        remote = f"{self.cfg.target}:{self.cfg.staging_dir}/{remote_name}"
        # --mkpath creates the staging dir on the first push (rsync >= 3.2.3)
        self._run(["rsync", "-a", "--mkpath", "-e", ssh, str(local), remote])

    def staged_names(self) -> list[str]:
        out = self._run(
            _ssh_command_parts(self.cfg.ssh_key)
            + [self.cfg.target, "ls", "-1", "--", self.cfg.staging_dir]
        )
        return [line for line in out.splitlines() if line.strip()]

    def remove(self, remote_name: str) -> None:
        self._run(
            _ssh_command_parts(self.cfg.ssh_key)
            + [self.cfg.target, "rm", "-f", "--", f"{self.cfg.staging_dir}/{remote_name}"]
        )


@dataclass
class PassResult:
    selected: int
    uploaded: int
    acks: int
    failures: int
    no_meta: int


def local_chunk_for(data_dir: Path, staged_chunk_name: str) -> Path | None:
    """The local ring path a staged ack belongs to, or None when the name
    isn't one of ours."""
    staged = parse_staged_chunk_name(staged_chunk_name)
    if staged is None:
        return None
    return data_dir / staged.symbol / staged.stream / staged.day / staged.file_name


def run_pass(
    cfg: ShipConfig,
    transport: Transport,
    now: Callable[[], float] = time.time,
) -> PassResult:
    """One ship pass. Never raises for a transport condition — the node
    buffers; the next pass retries."""
    result = PassResult(selected=0, uploaded=0, acks=0, failures=0, no_meta=0)
    t = now()

    selected = [c for c in scan_chunks(cfg.data_dir) if not c.shipped and t - c.mtime >= cfg.min_age_seconds]
    uploadable: list[tuple[ChunkInfo, str]] = []
    for c in selected:
        name = staged_chunk_name(c.symbol, c.stream, c.day, c.path.name)
        if not chunk_meta_path(c.path).exists():
            # The chunk closes (rename) a moment before its meta is written;
            # min_age normally outlives that gap, and re-uploading without
            # meta would only earn the pair a quarantine on arrival.
            log.warning("chunk %s has no .meta.json yet; leaving it for a later pass", c.path)
            result.no_meta += 1
            continue
        uploadable.append((c, name))
    result.selected = len(selected)

    for c, name in uploadable:
        try:
            transport.push(c.path, name)
            transport.push(chunk_meta_path(c.path), name + ".meta.json")
        except TransportError as exc:
            # One unreachable host fails the whole upload phase: retrying
            # the remaining chunks against it would only multiply the wait.
            log.warning("ship: upload failed (%s); ending the pass — the ring buffers", exc)
            result.failures += 1
            break
        result.uploaded += 1
        log.info("shipped %s", name)

    # Acks, for this pass's uploads and for any left over from a pass that
    # ended after placing one. The ack means the chunk is in the lake; the
    # local mark hands retention to the pruner.
    try:
        names = transport.staged_names()
    except TransportError as exc:
        log.warning("ship: listing the staging dir failed (%s); no acks this pass", exc)
        result.failures += 1
        names = []
    for name in names:
        if not name.endswith(".ack"):
            continue
        base = name[: -len(".ack")]
        local = local_chunk_for(cfg.data_dir, base)
        if local is None:
            continue  # not a staged name this pipeline wrote
        if not local.exists():
            # Already purged (the pruner saw an earlier ack mark): staging
            # must not keep the ack.
            try:
                transport.remove(name)
            except TransportError as exc:
                log.warning("ship: removing stale ack %s failed (%s)", name, exc)
                result.failures += 1
            continue
        ack = ack_path(local)
        if not ack.exists():
            ack.touch()
        try:
            transport.remove(name)
        except TransportError as exc:
            # The local mark is already placed; the next pass removes the
            # staged copy (and re-marks, idempotently).
            log.warning("ship: removing ack %s failed (%s)", name, exc)
            result.failures += 1
            continue
        result.acks += 1
        log.info("ack collected for %s", base)

    log.info(
        "ship pass: selected=%d uploaded=%d acks=%d failures=%d (chunks without meta: %d)",
        result.selected, result.uploaded, result.acks, result.failures, result.no_meta,
    )
    return result


def run_loop(cfg: ShipConfig, transport: Transport, stop: threading.Event) -> None:
    """A pass every interval until `stop` is set. Never raises: a pass's
    transport conditions are counted inside it, and anything unexpected is
    logged and survived — the loop outlives any single pass."""
    while not stop.is_set():
        try:
            run_pass(cfg, transport)
        except Exception:
            log.exception("ship pass failed unexpectedly; continuing")
        stop.wait(cfg.interval_seconds)


def main(argv: list[str] | None = None, transport_factory: Callable[[ShipConfig], Transport] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        stream=sys.stdout,
    )
    parser = argparse.ArgumentParser(description="Ship recorder chunks to the oryx staging dir.")
    parser.add_argument("--loop", action="store_true", help="run a pass every SHIP_INTERVAL_SECONDS")
    args = parser.parse_args(argv)
    try:
        cfg = load()
    except config.ConfigError as exc:
        log.error("can't start: %s", exc)
        return 2
    transport = (transport_factory or RsyncTransport)(cfg)
    if not args.loop:
        return 0 if run_pass(cfg, transport).failures == 0 else 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except ValueError:  # not the main thread (tests)
            pass
    log.info("shipper loop: every %ss from %s to %s:%s", cfg.interval_seconds, cfg.data_dir, cfg.target, cfg.staging_dir)
    run_loop(cfg, transport, stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())