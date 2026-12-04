import pytest

from recorder import config


def test_defaults_record_everything_the_venue_offers(make_cfg):
    cfg = make_cfg()
    assert cfg.venue.name == "binance-usdm"
    assert cfg.symbols == ("BTCUSDT",)
    assert cfg.streams == ("forceOrder", "markPrice@1s", "bookTicker")
    assert cfg.rest == ("openInterest", "premiumIndex")
    assert cfg.rest_seconds == 300
    assert cfg.backfill_oi is False
    assert cfg.port == 9091


def test_streams_are_split_by_connection_group(make_cfg):
    cfg = make_cfg(RECORDER_SYMBOLS="btcusdt, ETHUSDT")
    assert cfg.symbols == ("BTCUSDT", "ETHUSDT")
    # the /market vs /public split the btc recorder found the hard way
    assert cfg.subscriptions() == {
        "market": [
            "btcusdt@forceOrder", "ethusdt@forceOrder",
            "btcusdt@markPrice@1s", "ethusdt@markPrice@1s",
        ],
        "public": ["btcusdt@bookTicker", "ethusdt@bookTicker"],
    }


def test_duplicates_and_blanks_are_dropped(make_cfg):
    cfg = make_cfg(RECORDER_SYMBOLS="BTCUSDT,,btcusdt , ETHUSDT", RECORDER_STREAMS="bookTicker,bookTicker")
    assert cfg.symbols == ("BTCUSDT", "ETHUSDT")
    assert cfg.streams == ("bookTicker",)


@pytest.mark.parametrize(
    "env, message",
    [
        ({"RECORDER_SYMBOLS": ""}, "RECORDER_SYMBOLS is required"),
        ({"RECORDER_SYMBOLS": "BTC-USDT"}, "aren't a venue symbol"),
        ({"RECORDER_VENUE": "kraken"}, "RECORDER_VENUE 'kraken'"),
        ({"RECORDER_STREAMS": "depth20@100ms"}, "doesn't offer: ['depth20@100ms']"),
        ({"RECORDER_REST": "fundingRate"}, "doesn't offer: ['fundingRate']"),
        ({"RECORDER_STREAMS": "", "RECORDER_REST": ""}, "nothing to record"),
        ({"RECORDER_REST_SECONDS": "30"}, "at least 60"),
        ({"RECORDER_REST_SECONDS": "5m"}, "whole number"),
        ({"RECORDER_PORT": "x"}, "port number"),
        ({"RECORDER_MARKET_STREAMS": "depth@arr"}, "doesn't offer: ['depth@arr']"),
        ({"RECORDER_SYMBOLS": "ALL"}, "aren't a venue symbol"),
        ({"RECORDER_SYMBOLS": "", "RECORDER_MARKET_STREAMS": ""}, "RECORDER_SYMBOLS is required"),
    ],
)
def test_bad_settings_say_what_is_wrong(make_cfg, env, message):
    with pytest.raises(config.ConfigError, match=message.replace("[", r"\[").replace("]", r"\]")):
        make_cfg(**env)


def test_an_empty_stream_list_means_rest_only(make_cfg):
    cfg = make_cfg(RECORDER_STREAMS="")
    assert cfg.streams == ()
    assert cfg.subscriptions() == {}


def test_stream_dir_drops_the_rate_suffix():
    assert config.stream_dir("markPrice@1s") == "markPrice"
    assert config.stream_dir("forceOrder") == "forceOrder"


def test_market_wide_streams_need_no_symbols(make_cfg):
    cfg = make_cfg(RECORDER_SYMBOLS="", RECORDER_MARKET_STREAMS="forceOrder@arr")
    assert cfg.symbols == ()
    # the per-symbol defaults stay empty without symbols to apply them to
    assert (cfg.streams, cfg.rest) == ((), ())
    assert cfg.market_streams == ("forceOrder@arr",)
    # verified live 2026-10-27: /market delivers it, /public delivers nothing
    assert cfg.subscriptions() == {"market": ["!forceOrder@arr"]}


def test_market_wide_streams_join_their_group_beside_the_symbols(make_cfg):
    cfg = make_cfg(RECORDER_MARKET_STREAMS="forceOrder@arr, markPrice@arr", RECORDER_STREAMS="forceOrder")
    assert cfg.subscriptions() == {"market": ["btcusdt@forceOrder", "!forceOrder@arr", "!markPrice@arr"]}


def test_stream_identity_files_market_wide_streams_under_ALL():
    assert config.stream_identity("btcusdt@markPrice@1s") == ("BTCUSDT", "markPrice@1s")
    assert config.stream_identity("!forceOrder@arr") == ("ALL", "forceOrder@arr")
    assert config.stream_dir("forceOrder@arr") == "forceOrder"


def test_chunked_mode_is_off_by_default(make_cfg):
    cfg = make_cfg()
    assert cfg.chunk_seconds == 0
    assert cfg.chunk_ack_retention_seconds == 7200
    assert (cfg.chunk_ship_disk_pct, cfg.chunk_shed_disk_pct) == (85, 90)
    assert cfg.chunk_shed_order == ("bookTicker", "markPrice", "forceOrder", "snapshots")


def test_chunk_settings_parse(make_cfg):
    cfg = make_cfg(
        RECORDER_CHUNK_SECONDS="300",
        RECORDER_CHUNK_ACK_RETENTION_SECONDS="600",
        RECORDER_CHUNK_SHIP_DISK_PCT="80",
        RECORDER_CHUNK_SHED_DISK_PCT="95",
        RECORDER_CHUNK_SHED_ORDER="bookTicker, snapshots",
    )
    assert cfg.chunk_seconds == 300
    assert cfg.chunk_ack_retention_seconds == 600
    assert (cfg.chunk_ship_disk_pct, cfg.chunk_shed_disk_pct) == (80, 95)
    assert cfg.chunk_shed_order == ("bookTicker", "snapshots")


@pytest.mark.parametrize(
    "env, message",
    [
        ({"RECORDER_CHUNK_SECONDS": "abc"}, "RECORDER_CHUNK_SECONDS must be a whole number"),
        ({"RECORDER_CHUNK_SECONDS": "30"}, "or at least 60"),
        ({"RECORDER_CHUNK_SECONDS": "300", "RECORDER_CHUNK_ACK_RETENTION_SECONDS": "0"}, "above 0"),
        ({"RECORDER_CHUNK_SECONDS": "300", "RECORDER_CHUNK_SHIP_DISK_PCT": "101"}, "between 1 and 99"),
        ({"RECORDER_CHUNK_SECONDS": "300", "RECORDER_CHUNK_SHED_DISK_PCT": "85"}, "must be above RECORDER_CHUNK_SHIP_DISK_PCT"),
        ({"RECORDER_CHUNK_SECONDS": "300", "RECORDER_CHUNK_SHED_DISK_PCT": "abc"}, "RECORDER_CHUNK_SHED_DISK_PCT must be a whole number"),
    ],
)
def test_bad_chunk_settings_say_what_is_wrong(make_cfg, env, message):
    with pytest.raises(config.ConfigError, match=message):
        make_cfg(**env)
