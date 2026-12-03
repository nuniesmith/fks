"""The gap auditor: hole detection per stream kind, ledger reconciliation,
and the read-only guarantee against the lake. Synthetic lakes in tmp dirs."""

import gzip
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from recorder import gap_audit

DAY = "2026-12-01"
DAY_START = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)
MIN = 60_000


def ms(hour: int, minute: int = 0, second: int = 0) -> int:
    return DAY_START + (hour * 60 + minute) * 60_000 + second * 1000


def hf_line(recv_ms: int, stream: str = "btcusdt@bookTicker") -> str:
    return json.dumps(
        {"recv_ts_ms": recv_ms, "stream": stream, "data": {"E": recv_ms}},
        separators=(",", ":"),
    )


def kline_line(open_ms: int, interval: str = "1m") -> str:
    return json.dumps(
        {
            "recv_ts_ms": open_ms + 500,
            "stream": f"btcusdt@kline_{interval}",
            "data": {"e": "kline", "E": open_ms + 500, "s": "BTCUSDT", "k": {"t": open_ms, "i": interval}},
        },
        separators=(",", ":"),
    )


def ledger_line(start_ms: int, end_ms: int, reason: str = "disconnect", group: str = "public") -> str:
    return json.dumps({"group": group, "start_ms": start_ms, "end_ms": end_ms, "reason": reason})


def write_day(
    tmp_path: Path, lines, symbol: str = "BTCUSDT", stream: str = "bookTicker", day: str = DAY, gz: bool = False
) -> Path:
    tree = tmp_path / "lake" / symbol / stream
    tree.mkdir(parents=True, exist_ok=True)
    path = tree / f"{day}.jsonl.gz" if gz else tree / f"{day}.jsonl"
    if gz:
        path.write_bytes(gzip.compress(("".join(line + "\n" for line in lines)).encode("utf-8")))
    else:
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def write_ledger(tmp_path: Path, lines, day: str = DAY) -> Path:
    gaps = tmp_path / "lake" / "_gaps"
    gaps.mkdir(parents=True, exist_ok=True)
    path = gaps / f"{day}.jsonl"
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def audit_cfg(tmp_path: Path, **over) -> gap_audit.AuditConfig:
    cfg = {
        "lake_dir": tmp_path / "lake",
        "output": tmp_path / "lake" / "_quality" / "data_quality_gaps.jsonl",
        "hf_threshold_ms": 60_000,
        "snapshot_threshold_ms": 2 * 300 * 1000,
    }
    cfg.update(over)
    return gap_audit.AuditConfig(**cfg)


def run(cfg: gap_audit.AuditConfig) -> gap_audit.AuditResult:
    return gap_audit.run_pass(cfg)


def read_output(cfg: gap_audit.AuditConfig) -> list[dict]:
    return [json.loads(line) for line in cfg.output.read_text(encoding="utf-8").splitlines()]


def tree_hashes(root: Path) -> dict[str, str]:
    """Every file under root outside the output dir, by relative path and
    content digest — the before/after fingerprint the read-only test
    compares."""
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and "_quality" not in path.parts:
            out[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


# ------------------------------------------------------------------ klines


def test_kline_day_reports_exactly_the_missing_buckets(tmp_path):
    lines = [kline_line(DAY_START + bucket * MIN) for bucket in range(60) if bucket not in (31, 32, 33, 34, 35, 50, 51)]
    write_day(tmp_path, lines, stream="kline_1m")

    result = run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"]) for r in records] == [
        (DAY_START + 31 * MIN, DAY_START + 36 * MIN),
        (DAY_START + 50 * MIN, DAY_START + 52 * MIN),
    ]
    assert records[0]["seconds"] == 300.0 and records[1]["seconds"] == 120.0
    assert all(r["source"] == "data-scan" and r["explained"] is False for r in records)
    assert all(r["symbol"] == "BTCUSDT" and r["stream"] == "kline_1m" and r["day"] == DAY for r in records)
    assert result.holes == 2 and result.hole_seconds == 420.0
    assert result.unexplained_holes == 2 and result.unexplained_seconds == 420.0


def test_kline_buckets_follow_the_payloads_own_interval(tmp_path):
    # A 1h stream: bucketing at 1 minute would report 59 silent minutes per
    # hour; the payload's own `i` says the bucket is the hour.
    lines = [kline_line(DAY_START + hour * 3_600_000, interval="1h") for hour in range(24) if hour != 5]
    write_day(tmp_path, lines, stream="kline_1h")

    run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"], r["seconds"]) for r in records] == [
        (DAY_START + 5 * 3_600_000, DAY_START + 6 * 3_600_000, 3600.0)
    ]


def test_kline_day_without_a_declared_interval_buckets_at_one_minute(tmp_path):
    lines = []
    for bucket in range(5):
        line = json.loads(kline_line(DAY_START + bucket * MIN))
        del line["data"]["k"]["i"]  # no interval field: the 1m default applies
        lines.append(json.dumps(line, separators=(",", ":")))
    del lines[3]  # minute 3 missing
    write_day(tmp_path, lines, stream="kline_1m")

    run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"]) for r in records] == [
        (DAY_START + 3 * MIN, DAY_START + 4 * MIN)
    ]


# ------------------------------------------------------ high-frequency, poll


def test_bookticker_silence_is_one_hole_and_a_dense_day_has_none(tmp_path):
    lines = [hf_line(DAY_START + i * 1000) for i in range(601)]  # 00:00–00:10
    lines += [hf_line(DAY_START + 900_000 + i * 1000) for i in range(60)]  # 5 min later
    write_day(tmp_path, lines)

    result = run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"], r["seconds"]) for r in records] == [
        (DAY_START + 600_000, DAY_START + 900_000, 300.0)
    ]
    assert result.holes == 1 and result.hole_seconds == 300.0

    dense = [hf_line(DAY_START + i * 1000) for i in range(3600)]
    write_day(tmp_path, dense, stream="bookTicker2")
    result2 = run(audit_cfg(tmp_path))
    assert result2.holes == 1  # the first day's hole; the dense day adds none


def test_snapshot_cadence_holes_beyond_twice_the_cadence(tmp_path):
    # Polls every 300 s; a 700 s stretch is a hole, back-to-cadence after is not.
    polls = [ms(0, 0, s) for s in (0, 300, 600, 900, 1200, 1500, 2200, 2500)]
    lines = [hf_line(t, stream="btcusdt@rest:snapshots") for t in polls]
    write_day(tmp_path, lines, stream="snapshots")

    run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"], r["seconds"]) for r in records] == [
        (ms(0, 25, 0), ms(0, 36, 40), 700.0)
    ]


def test_thresholds_are_configurable(tmp_path):
    polls = [ms(0, 0, s) for s in (0, 90, 180)]  # 90 s apart: a hole at 60 s, none at 120 s
    lines = [hf_line(t, stream="btcusdt@rest:snapshots") for t in polls]
    write_day(tmp_path, lines, stream="snapshots")

    run(audit_cfg(tmp_path, snapshot_threshold_ms=2 * 120 * 1000))
    assert read_output(audit_cfg(tmp_path)) == []

    run(audit_cfg(tmp_path, snapshot_threshold_ms=2 * 30 * 1000))
    assert len(read_output(audit_cfg(tmp_path))) == 2


# ------------------------------------------------------------------ ledger


def test_ledger_reconciliation_explains_only_covered_holes(tmp_path):
    lines = [hf_line(DAY_START + i * 1000) for i in range(100)]
    lines += [hf_line(DAY_START + 600_000 + i * 1000) for i in range(100)]  # hole 1
    lines += [hf_line(DAY_START + 1_200_000 + i * 1000) for i in range(100)]  # hole 2
    write_day(tmp_path, lines)
    # The ledger admits hole 1 (partially) and one entry nothing explains.
    write_ledger(
        tmp_path,
        [ledger_line(DAY_START + 600_000 - 5_000, DAY_START + 650_000), ledger_line(DAY_START + 5_000_000, DAY_START + 5_100_000)],
    )

    result = run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [r["explained"] for r in records] == [True, False]
    assert result.ledger_entries == 2 and result.ledger_noise == 1
    assert result.unexplained_holes == 1


def test_an_entry_spanning_midnight_explains_a_hole_from_its_previous_day_file(tmp_path):
    lines = [hf_line(DAY_START + i * 1000) for i in range(30)]
    lines += [hf_line(DAY_START + 120_000 + i * 1000) for i in range(70)]  # hole: +29 s to +120 s
    write_day(tmp_path, lines)
    # The outage began the previous UTC day; its entry is filed there.
    write_ledger(tmp_path, [ledger_line(DAY_START - 120_000, DAY_START + 60_000)], day="2026-11-30")

    result = run(audit_cfg(tmp_path))

    assert read_output(audit_cfg(tmp_path))[0]["explained"] is True
    assert result.ledger_noise == 0


# ------------------------------------------------------------- read-only


def test_the_lake_is_byte_identical_after_a_pass(tmp_path):
    write_day(tmp_path, [hf_line(DAY_START + i * 1000) for i in range(0, 600, 7)])
    write_day(tmp_path, [hf_line(DAY_START + i * 1000) for i in range(0, 600, 40)], day="2026-11-30", gz=True)
    write_day(tmp_path, [kline_line(DAY_START + b * MIN) for b in range(0, 60, 2)], stream="kline_1m")
    write_day(tmp_path, [hf_line(t, stream="all@forceOrder") for t in (DAY_START, DAY_START + 3_600_000)], symbol="ALL", stream="forceOrder")
    write_day(tmp_path, [hf_line(ms(0, 0, s), stream="btcusdt@rest:snapshots") for s in range(0, 1800, 300)], stream="snapshots")
    write_ledger(tmp_path, [ledger_line(DAY_START, DAY_START + 60_000)])
    (tmp_path / "lake" / "_state").mkdir()
    (tmp_path / "lake" / "_state" / "status.json").write_text("{}")

    before = tree_hashes(tmp_path / "lake")
    result = run(audit_cfg(tmp_path))
    after = tree_hashes(tmp_path / "lake")

    assert before == after  # same files, same bytes: nothing created, modified or deleted
    assert result.holes > 0  # the pass found real holes while touching nothing
    assert sorted(p.name for p in (tmp_path / "lake" / "_quality").iterdir()) == [
        "data_quality_gaps.jsonl"
    ]


def test_the_output_can_live_outside_the_lake(tmp_path):
    write_day(tmp_path, [hf_line(DAY_START), hf_line(DAY_START + 600_000)])
    output = tmp_path / "elsewhere" / "gaps.jsonl"

    run(audit_cfg(tmp_path, output=output))

    assert output.exists()
    assert not (tmp_path / "lake" / "_quality").exists()


# --------------------------------------------- empty lakes, malformed lines


def test_an_empty_lake_is_a_clean_pass_with_zero_records(tmp_path):
    (tmp_path / "lake").mkdir()

    result = run(audit_cfg(tmp_path))

    assert result.days_scanned == 0 and result.holes == 0 and result.records == []
    assert result.ledger_entries == 0 and result.malformed_lines == 0
    assert cfg_output_is_empty(audit_cfg(tmp_path))
    assert main_exit_is(tmp_path, 0)


def cfg_output_is_empty(cfg: gap_audit.AuditConfig) -> bool:
    return cfg.output.exists() and cfg.output.read_text(encoding="utf-8") == ""


def main_exit_is(tmp_path: Path, expected: int) -> bool:
    return gap_audit.main(["--lake-dir", str(tmp_path / "lake")]) == expected


def test_malformed_lines_are_counted_and_never_fatal(tmp_path):
    good = [hf_line(DAY_START + i * 1000) for i in range(100)]
    good += [hf_line(DAY_START + 600_000 + i * 1000) for i in range(100)]
    lines: list[str] = []
    for i, line in enumerate(good):
        lines.append(line)
        if i % 10 == 0:
            lines.append("this is not json")
            lines.append(json.dumps({"stream": "btcusdt@bookTicker"}))  # no recv_ts_ms
            lines.append(json.dumps({"recv_ts_ms": "soon", "data": {}}))  # recv_ts_ms not a number
    write_day(tmp_path, lines)
    write_ledger(tmp_path, ["not json either"])

    result = run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"]) for r in records] == [
        (DAY_START + 99_000, DAY_START + 600_000)
    ]
    assert result.malformed_lines == 3 * 20
    assert result.ledger_malformed_lines == 1
    assert result.holes == 1


def test_both_forms_of_a_day_scan_as_one(tmp_path):
    # The recorder restarted mid-day: the closed half (.gz) and the open one,
    # with a silence spanning the restart the ledger never recorded.
    write_day(tmp_path, [hf_line(DAY_START + i * 1000) for i in range(0, 600, 10)], gz=True)
    write_day(tmp_path, [hf_line(DAY_START + 1_200_000 + i * 1000) for i in range(0, 600, 10)])

    result = run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["start_ts_ms"], r["end_ts_ms"]) for r in records] == [
        (DAY_START + 590_000, DAY_START + 1_200_000)
    ]
    assert result.day_files_scanned == 2 and result.days_scanned == 1


# -------------------------------------------------------- classification


def test_sporadic_streams_are_not_scanned_and_unknowns_default_to_high_frequency(tmp_path):
    # forceOrder: hours of legal silence must not become holes.
    write_day(tmp_path, [hf_line(t, stream="btcusdt@forceOrder") for t in (DAY_START, DAY_START + 4 * 3_600_000)], stream="forceOrder")
    # An unknown stream type: treated as high-frequency, and the summary says so.
    write_day(tmp_path, [hf_line(DAY_START), hf_line(DAY_START + 300_000)], stream="widgetFeed")

    result = run(audit_cfg(tmp_path))

    records = read_output(audit_cfg(tmp_path))
    assert [(r["stream"], r["start_ts_ms"], r["end_ts_ms"]) for r in records] == [
        ("widgetFeed", DAY_START, DAY_START + 300_000)
    ]  # forceOrder's silence is not a hole; widgetFeed's 300 s stretch is
    assert result.streams == {
        "forceOrder": "sporadic (not scanned)",
        "widgetFeed": gap_audit.KIND_HIGH_FREQUENCY,  # treated as HF, said so
    }


def test_an_unnamed_kline_stream_is_recognized_from_its_payloads(tmp_path):
    lines = [kline_line(DAY_START + b * MIN) for b in range(10) if b != 4]
    write_day(tmp_path, lines, stream="mysteryFeed")

    result = run(audit_cfg(tmp_path))

    assert result.streams["mysteryFeed"] == gap_audit.KIND_KLINE
    assert [(r["start_ts_ms"], r["end_ts_ms"]) for r in read_output(audit_cfg(tmp_path))] == [
        (DAY_START + 4 * MIN, DAY_START + 5 * MIN)
    ]


# ------------------------------------------------------------ exits, CLI


def test_a_missing_lake_dir_cannot_run(tmp_path):
    assert gap_audit.main(["--lake-dir", str(tmp_path / "nowhere")]) == 2


def test_cli_flags_override_env_and_defaults(tmp_path, monkeypatch):
    write_day(tmp_path, [hf_line(DAY_START), hf_line(DAY_START + 90_000)])
    output = tmp_path / "out" / "gaps.jsonl"
    monkeypatch.setenv("GAP_AUDIT_LAKE_DIR", str(tmp_path / "lake"))
    monkeypatch.setenv("GAP_AUDIT_OUTPUT", str(output))
    monkeypatch.setenv("GAP_AUDIT_HF_THRESHOLD_SECONDS", "120")

    # env alone drives it: 90 s apart is no hole at the env's 120 s threshold...
    assert gap_audit.main([]) == 0
    assert read_output(gap_audit.load()) == []

    # ...and the CLI threshold (60 s) overrides the env, turning it into one.
    assert gap_audit.main(["--hf-threshold-seconds", "60"]) == 0
    assert [(r["start_ts_ms"], r["end_ts_ms"]) for r in read_output(gap_audit.load())] == [
        (DAY_START, DAY_START + 90_000)
    ]
    assert not (tmp_path / "lake" / "_quality").exists()


def test_load_rejects_a_relative_lake_dir_and_bad_thresholds():
    with pytest.raises(gap_audit.AuditError):
        gap_audit.load({"GAP_AUDIT_LAKE_DIR": "relative/path"})
    with pytest.raises(gap_audit.AuditError):
        gap_audit.load({"GAP_AUDIT_LAKE_DIR": "/l", "GAP_AUDIT_HF_THRESHOLD_SECONDS": "0"})
    with pytest.raises(gap_audit.AuditError):
        gap_audit.load({"GAP_AUDIT_LAKE_DIR": "/l", "GAP_AUDIT_HF_THRESHOLD_SECONDS": "soon"})