"""Recorder configuration, read from the environment.

The spawner sets these from a recorder template's form (EDGE_FACTORY_PLAN
§5.2); the same names work by hand with `docker run -e ...`.

  RECORDER_VENUE         venue id; only `binance-usdm` so far
  RECORDER_SYMBOLS       comma-separated, e.g. BTCUSDT,ETHUSDT; required
                         unless RECORDER_MARKET_STREAMS is set
  RECORDER_STREAMS       per-symbol websocket streams (default: all the
                         venue offers)
  RECORDER_MARKET_STREAMS  market-wide streams, one feed for every symbol,
                         e.g. forceOrder@arr (every liquidation on the
                         exchange); filed under the symbol folder ALL
                         (default: none)
  RECORDER_REST          REST snapshot kinds (default: all the venue offers)
  RECORDER_REST_SECONDS  seconds between REST snapshots (default 300, min 60)
  RECORDER_BACKFILL_OI   1 = also backfill open interest from Binance Vision
                         daily metrics files, as the btc recorder did when its
                         REST access was geo-blocked (default 0)
  RECORDER_CHUNK_SECONDS 0 = the day-file layout (default, today's behaviour);
                         N >= 60 = chunked mode: close an immutable gzip chunk
                         every N seconds under
                         <SYMBOL>/<stream>/<YYYY-MM-DD>/<HHMM>.jsonl.gz, with a
                         .meta.json beside each chunk and a pruner that frees
                         shipped/acked chunks under disk pressure (chunks.py)
  RECORDER_CHUNK_ACK_RETENTION_SECONDS  purge a shipped chunk this long after
                         its .ack appeared (default 7200)
  RECORDER_CHUNK_SHIP_DISK_PCT         data-dir filesystem percent used at
                         which every shipped chunk is purged at once (85)
  RECORDER_CHUNK_SHED_DISK_PCT         percent used at which the oldest
                         unshipped chunks are shed as well (90)
  RECORDER_CHUNK_SHED_ORDER            which streams' unshipped chunks go
                         first (comma-separated folder names; default
                         bookTicker,markPrice,forceOrder,snapshots)
  DATA_DIR               where files go (default /data)
  RECORDER_PORT          the /health, /metrics, /status, /healthz port (default 9091)
  FKS_BOT_ID             set by the spawner; names this instance in logs
  HTTPS_PROXY            optional egress proxy
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


class ConfigError(ValueError):
    """A setting the recorder can't run with; the message says which."""


@dataclass(frozen=True)
class Venue:
    name: str
    rest_base: str
    # connection group -> combined-stream websocket base URL
    ws_bases: dict[str, str]
    # stream, as named in RECORDER_STREAMS -> the connection group it needs
    streams: dict[str, str]
    # REST snapshot kind -> (path, key in the recorded snapshot)
    rest: dict[str, tuple[str, str]]
    # daily metrics zip, formatted with {symbol} and {day}
    vision_metrics: str | None = None
    # market-wide stream, as named in RECORDER_MARKET_STREAMS -> (connection
    # group, the venue's spelling)
    market_streams: dict[str, tuple[str, str]] = field(default_factory=dict)


# Binance split its futures websocket streams across /public, /market and
# /private base paths, and the legacy combined base acknowledges a market
# subscription but never delivers a message (found by the btc recorder on
# 2026-10-21), so each base path gets its own connection.
BINANCE_USDM = Venue(
    name="binance-usdm",
    rest_base="https://fapi.binance.com",
    ws_bases={
        "market": "wss://fstream.binance.com/market/stream",
        "public": "wss://fstream.binance.com/public/stream",
    },
    streams={
        "forceOrder": "market",
        "markPrice@1s": "market",
        "bookTicker": "public",
    },
    rest={
        "openInterest": ("/fapi/v1/openInterest", "open_interest"),
        "premiumIndex": ("/fapi/v1/premiumIndex", "premium_index"),
    },
    vision_metrics=(
        "https://data.binance.vision/data/futures/um/daily/metrics/"
        "{symbol}/{symbol}-metrics-{day}.zip"
    ),
    # Verified on oryx 2026-10-27: both deliver on /market and NOTHING on
    # /public (the same trap as the per-symbol streams). forceOrder@arr is
    # every liquidation on the exchange (~0.7 msg/s); markPrice@arr carries
    # every symbol's mark price and funding (~229 symbols a message).
    market_streams={
        "forceOrder@arr": ("market", "!forceOrder@arr"),
        "markPrice@arr": ("market", "!markPrice@arr"),
    },
)

VENUES = {v.name: v for v in (BINANCE_USDM,)}

SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,20}$")

# The symbol folder market-wide streams are filed under.
MARKET_SYMBOL = "ALL"


@dataclass(frozen=True)
class Config:
    venue: Venue
    symbols: tuple[str, ...]
    streams: tuple[str, ...]
    market_streams: tuple[str, ...]
    rest: tuple[str, ...]
    rest_seconds: int
    backfill_oi: bool
    chunk_seconds: int
    chunk_ack_retention_seconds: int
    chunk_ship_disk_pct: int
    chunk_shed_disk_pct: int
    chunk_shed_order: tuple[str, ...]
    data_dir: Path
    port: int
    bot_id: str
    proxy: str | None

    def subscriptions(self) -> dict[str, list[str]]:
        """Connection group -> the stream names to subscribe on it, as the
        venue spells them (e.g. `btcusdt@forceOrder`, `!forceOrder@arr`)."""
        groups: dict[str, list[str]] = {}
        for stream in self.streams:
            group = self.venue.streams[stream]
            for symbol in self.symbols:
                groups.setdefault(group, []).append(f"{symbol.lower()}@{stream}")
        for name in self.market_streams:
            group, spelling = self.venue.market_streams[name]
            groups.setdefault(group, []).append(spelling)
        return groups


def stream_identity(name: str) -> tuple[str, str]:
    """(symbol folder, stream) for a subscribed stream name:
    `btcusdt@forceOrder` -> (BTCUSDT, forceOrder);
    `!forceOrder@arr` -> (ALL, forceOrder@arr)."""
    if name.startswith("!"):
        return MARKET_SYMBOL, name[1:]
    symbol, stream = name.split("@", 1)
    return symbol.upper(), stream


def stream_dir(stream: str) -> str:
    """The folder a stream's files go in: `markPrice@1s` -> `markPrice`,
    `forceOrder@arr` -> `forceOrder` (under ALL/)."""
    return stream.split("@", 1)[0]


def _list(raw: str | None) -> list[str]:
    if raw is None:
        return []
    out: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def _int_setting(env: Mapping[str, str], name: str, default: str) -> int:
    try:
        return int(env.get(name, default))
    except ValueError:
        raise ConfigError(f"{name} must be a whole number") from None


def load(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env

    venue_name = env.get("RECORDER_VENUE", "binance-usdm").strip()
    venue = VENUES.get(venue_name)
    if venue is None:
        raise ConfigError(f"RECORDER_VENUE {venue_name!r} is not one of {sorted(VENUES)}")

    market_streams = _list(env.get("RECORDER_MARKET_STREAMS"))
    unknown = [s for s in market_streams if s not in venue.market_streams]
    if unknown:
        raise ConfigError(
            f"RECORDER_MARKET_STREAMS has streams {venue.name} doesn't offer: {unknown} "
            f"(offered: {list(venue.market_streams)})"
        )

    symbols = [s.upper() for s in _list(env.get("RECORDER_SYMBOLS"))]
    if not symbols and not market_streams:
        raise ConfigError(
            "RECORDER_SYMBOLS is required (e.g. BTCUSDT) unless RECORDER_MARKET_STREAMS is set"
        )
    bad = [s for s in symbols if not SYMBOL_RE.match(s) or s == MARKET_SYMBOL]
    if bad:
        raise ConfigError(f"RECORDER_SYMBOLS has symbols that aren't a venue symbol: {bad}")
    symbols = list(dict.fromkeys(symbols))

    # Per-symbol defaults only apply when there are symbols to apply them to.
    if "RECORDER_STREAMS" in env:
        streams = _list(env["RECORDER_STREAMS"])
    else:
        streams = list(venue.streams) if symbols else []
    unknown = [s for s in streams if s not in venue.streams]
    if unknown:
        raise ConfigError(
            f"RECORDER_STREAMS has streams {venue.name} doesn't offer: {unknown} "
            f"(offered: {list(venue.streams)})"
        )

    if "RECORDER_REST" in env:
        rest = _list(env["RECORDER_REST"])
    else:
        rest = list(venue.rest) if symbols else []
    unknown = [r for r in rest if r not in venue.rest]
    if unknown:
        raise ConfigError(
            f"RECORDER_REST has kinds {venue.name} doesn't offer: {unknown} "
            f"(offered: {list(venue.rest)})"
        )

    if not market_streams and not (symbols and (streams or rest)):
        raise ConfigError(
            "nothing to record: no market-wide streams, and no per-symbol streams or REST snapshots"
        )

    try:
        rest_seconds = int(env.get("RECORDER_REST_SECONDS", "300"))
    except ValueError:
        raise ConfigError("RECORDER_REST_SECONDS must be a whole number of seconds") from None
    if rest_seconds < 60:
        raise ConfigError("RECORDER_REST_SECONDS must be at least 60")

    backfill = env.get("RECORDER_BACKFILL_OI", "0").strip().lower() in ("1", "true", "yes")
    if backfill and venue.vision_metrics is None:
        raise ConfigError(f"RECORDER_BACKFILL_OI isn't available for {venue.name}")

    chunk_seconds = _int_setting(env, "RECORDER_CHUNK_SECONDS", "0")
    if chunk_seconds != 0 and chunk_seconds < 60:
        raise ConfigError(
            "RECORDER_CHUNK_SECONDS must be 0 (day files, today's behaviour) or at least 60 "
            "(windows under a minute would share a <HHMM> chunk name)"
        )

    chunk_ack_retention_seconds = _int_setting(
        env, "RECORDER_CHUNK_ACK_RETENTION_SECONDS", "7200"
    )
    if chunk_seconds and chunk_ack_retention_seconds <= 0:
        raise ConfigError("RECORDER_CHUNK_ACK_RETENTION_SECONDS must be above 0")

    chunk_ship_disk_pct = _int_setting(env, "RECORDER_CHUNK_SHIP_DISK_PCT", "85")
    chunk_shed_disk_pct = _int_setting(env, "RECORDER_CHUNK_SHED_DISK_PCT", "90")
    for name, pct in (
        ("RECORDER_CHUNK_SHIP_DISK_PCT", chunk_ship_disk_pct),
        ("RECORDER_CHUNK_SHED_DISK_PCT", chunk_shed_disk_pct),
    ):
        if chunk_seconds and not 1 <= pct <= 99:
            raise ConfigError(f"{name} must be a percentage between 1 and 99")
    if chunk_seconds and chunk_shed_disk_pct <= chunk_ship_disk_pct:
        raise ConfigError(
            "RECORDER_CHUNK_SHED_DISK_PCT must be above RECORDER_CHUNK_SHIP_DISK_PCT: "
            "shedding unshipped data is the last resort, after the shipped chunks are freed"
        )

    chunk_shed_order = tuple(
        _list(env.get("RECORDER_CHUNK_SHED_ORDER"))
        or ["bookTicker", "markPrice", "forceOrder", "snapshots"]
    )

    try:
        port = int(env.get("RECORDER_PORT", "9091"))
    except ValueError:
        raise ConfigError("RECORDER_PORT must be a port number") from None

    proxy = env.get("HTTPS_PROXY") or env.get("https_proxy") or None

    return Config(
        venue=venue,
        symbols=tuple(symbols),
        streams=tuple(streams),
        market_streams=tuple(market_streams),
        rest=tuple(rest),
        rest_seconds=rest_seconds,
        backfill_oi=backfill,
        chunk_seconds=chunk_seconds,
        chunk_ack_retention_seconds=chunk_ack_retention_seconds,
        chunk_ship_disk_pct=chunk_ship_disk_pct,
        chunk_shed_disk_pct=chunk_shed_disk_pct,
        chunk_shed_order=chunk_shed_order,
        data_dir=Path(env.get("DATA_DIR", "/data")),
        port=port,
        bot_id=env.get("FKS_BOT_ID", "local"),
        proxy=proxy,
    )
