"""The staging-dir naming convention the shipper and the importer share.

The VPS shipper uploads each chunk under a flat, self-describing name, so the
staging dir on oryx is a single directory — easy to list over ssh, easy to
watch, no directory tree to recreate:

  <SYMBOL>__<stream>__<YYYY-MM-DD>__<HHMM>.jsonl.gz        the chunk's lines
  <same name>.meta.json                                    the chunk's meta
  <same name>.ack                                          the importer's ack

`<stream>` is the lake's folder name (`bookTicker`, `snapshots`, …), the one
`scan_chunks` reports — not the envelope's full stream name (`btcusdt@
bookTicker`), which the meta file carries. The importer rebuilds the lake
path `<lake_dir>/<SYMBOL>/<stream>/<day>.jsonl[.gz]` from the name alone.

The separator is `__` because no field today contains an underscore (symbols
are `[A-Z0-9]+`, stream folders come from the stream name before `@`, days
and chunk names are digits and dots). The parser anchors the day and chunk
name from the right, so a future stream folder containing an underscore
still parses.
"""

from __future__ import annotations

import re
from typing import NamedTuple

# A staged chunk name, parsed from the right so a stream folder with an
# underscore survives: symbol, stream (greedy), day, chunk file name.
STAGED_NAME_RE = re.compile(
    r"^(?P<symbol>[A-Z0-9]+)__(?P<stream>.+)__"
    r"(?P<day>\d{4}-\d{2}-\d{2})__"
    r"(?P<file_name>\d{4}(?:-\d+)?\.jsonl\.gz)$"
)

META_SUFFIX = ".meta.json"
ACK_SUFFIX = ".ack"


class StagedChunk(NamedTuple):
    """The ring path a staged name encodes. A NamedTuple so it compares
    equal to its field tuple in tests."""

    symbol: str
    stream: str
    day: str
    file_name: str

    def lake_relative(self) -> tuple[str, ...]:
        """The path under the lake tree the chunk merges into, minus the
        day file's own name (`<day>.jsonl[.gz]`)."""
        return (self.symbol, self.stream)


def staged_chunk_name(symbol: str, stream: str, day: str, file_name: str) -> str:
    return "__".join((symbol, stream, day, file_name))


def parse_staged_chunk_name(name: str) -> StagedChunk | None:
    """The ring path a staged name encodes, or None when `name` is not one
    (an ack's `.ack` must be stripped first; anything else unrecognized is
    none of the importer's business and is left alone)."""
    match = STAGED_NAME_RE.match(name)
    if match is None:
        return None
    return StagedChunk(**match.groupdict())


def meta_name_for(chunk_name: str) -> str:
    return chunk_name + META_SUFFIX


def ack_name_for(chunk_name: str) -> str:
    return chunk_name + ACK_SUFFIX