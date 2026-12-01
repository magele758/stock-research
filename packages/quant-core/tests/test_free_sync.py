"""Offline tests for the free-market sync pipeline. No live HTTP."""

from __future__ import annotations

from datetime import UTC, date, datetime
from urllib.parse import unquote

import httpx
import polars as pl
import pytest

from quant_core.lake.qa_sentinel import _check_2_corp_action_continuity, run_all_qa_checks
from quant_core.lake.store import CANONICAL_TABLES, QuantLake
from quant_core.lake.sync_pipeline import (
    build_canonical_tables,
    compute_disk_budget,
    filter_pit_financials,
    merge_daily_cache,
    resolve_fetch_start,
)
from quant_core.providers.base import ProviderUpstreamError
from quant_core.schemas import Market
from quant_core.providers.free_market import (
    SinaFreeProvider,
    TencentFreeProvider,
    apply_hfq_adjustment,
    extract_industry_nodes,
    is_cash_etf,
    parse_sina_hq_list,
    parse_sina_kline_60m,
    parse_sina_us_daily,
    parse_tencent_kline_payload,
    parse_tencent_quotes,
)

START = date(2024, 2, 1)
D2 = date(2024, 2, 2)
D3 = date(2024, 2, 5)
D4 = date(2024, 2, 6)


def _quote_text() -> str:
    parts = [""] * 50
    parts[0] = "1"
    parts[1] = "贵州茅台"
    parts[2] = "600519"
    parts[44] = "100.5"
    parts[45] = "200"
    return f'v_sh600519="{"~".join(parts)}";'


def _cache_row(symbol: str, market: str, trade_date: date, close: float, hfq: float, *, high=None, low=None, open_=None) -> dict:
    return {
        "symbol": symbol,
        "market": market,
        "trade_date": trade_date,
        "open": close if open_ is None else open_,
        "high": close if high is None else high,
        "low": close if low is None else low,
        "close": close,
        "volume_shares": 10_000,
        "amount_ccy": close * 10_000,
        "hfq_close": hfq,
        "source_id": "sina_us" if market == "US_EQ" else "tencent_free",
    }


def _moutai_rows() -> list[dict]:
    return [
        _cache_row("600519.SH", "CN_A", START, 10.0, 10.0, high=10.2, low=9.9, open_=10.0),
        _cache_row("600519.SH", "CN_A", D2, 10.0, 10.001, high=10.2, low=9.9, open_=10.0),
        _cache_row("600519.SH", "CN_A", D3, 9.9, 9.9 * 1.02, high=9.95, low=9.82, open_=9.85),
        _cache_row("600519.SH", "CN_A", D4, 5.0, 5.0 * 2.04, high=5.1, low=4.9, open_=5.0),
    ]


def test_tencent_parse_volume_and_quote_cap() -> None:
    payload = {
        "code": 0,
        "data": {
            "sh600519": {
                "day": [["2024-02-01", "10.0", "10.2", "10.5", "9.8", "12.5"]],
            }
        },
    }
    rows = parse_tencent_kline_payload(payload, "sh600519", hfq=False)
    assert rows[0][2] == "10.2"
    assert rows[0][3] == "10.5"
    from quant_core.providers.free_market import parse_tencent_bar_row

    parsed = parse_tencent_bar_row(rows[0])
    assert parsed is not None
    assert parsed["volume_shares"] == 1250
    assert parsed["open"] == 10.0
    assert parsed["close"] == 10.2
    assert parsed["high"] == 10.5
    assert parsed["low"] == 9.8

    meta = parse_tencent_quotes(_quote_text())
    assert meta["600519.SH"]["name"] == "贵州茅台"
    assert meta["600519.SH"]["float_market_cap"] == pytest.approx(100.5 * 1e8)
    assert meta["600519.SH"]["total_market_cap"] == pytest.approx(200 * 1e8)
    assert meta["600519.SH"]["is_st"] is False


def test_tencent_provider_mock_joins_hfq() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = unquote(str(request.url))
        seen.append(url)
        if "qt.gtimg.cn" in url:
            return httpx.Response(200, content=_quote_text().encode("gb18030"))
        if "800,hfq" in url:
            body = {"code": 0, "data": {"sh600519": {"hfqday": [["2024-02-01", "20", "20.4", "21", "19", "12.5"]]}}}
            return httpx.Response(200, json=body)
        body = {"code": 0, "data": {"sh600519": {"day": [["2024-02-01", "10.0", "10.2", "10.5", "9.8", "12.5"]]}}}
        return httpx.Response(200, json=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = TencentFreeProvider(client=client, max_attempts=1, max_concurrency=2)
    frame = provider.fetch_cn_bars(["600519.SH"], start_date=START, end_date=START)
    assert frame.height == 1
    assert frame["volume_shares"][0] == 1250
    assert frame["close"][0] == pytest.approx(10.2)
    assert frame["hfq_close"][0] == pytest.approx(20.4)
    assert frame["adj_factor"][0] == pytest.approx(20.4 / 10.2)
    assert any("800,hfq" in url for url in seen)
    assert any("fqkline" in url and "800,hfq" not in url for url in seen)

    meta = provider.fetch_cn_quote_meta(["600519.SH"])
    assert meta["600519.SH"]["name"] == "贵州茅台"

    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    broken = TencentFreeProvider(
        client=httpx.Client(transport=httpx.MockTransport(boom)),
        max_attempts=1,
    )
    with pytest.raises(ProviderUpstreamError):
        broken.fetch_cn_bars(["600519.SH"], start_date=START, end_date=START)


def test_hfq_adjustment_passes_qa02() -> None:
    bars, corp = apply_hfq_adjustment(pl.DataFrame(_moutai_rows()))
    by_day = {row["trade_date"]: row for row in bars.iter_rows(named=True)}
    assert by_day[START]["adj_factor"] == pytest.approx(by_day[D2]["adj_factor"])
    assert by_day[D3]["adj_factor"] == pytest.approx(1.02)
    assert by_day[D4]["adj_factor"] == pytest.approx(2.04)
    assert by_day[D3]["pre_close"] == pytest.approx(10.0 / 1.02)
    assert by_day[D4]["pre_close"] == pytest.approx(9.9 / 2.0)

    actions = {row["ex_date"]: row for row in corp.iter_rows(named=True)}
    assert actions[D3]["split_ratio"] == pytest.approx(1.0)
    assert actions[D3]["cash_dividend_per_share"] == pytest.approx(10.0 - 10.0 / 1.02)
    assert actions[D3]["bonus_share_ratio"] == pytest.approx(0.0)
    assert actions[D4]["split_ratio"] == pytest.approx(2.0)
    assert actions[D4]["cash_dividend_per_share"] == pytest.approx(0.0)

    check = _check_2_corp_action_continuity(bars, corp)
    assert check.status == "pass", check.detail


def test_sina_parse_filter_and_industry_cache(tmp_path) -> None:
    text = (
        '[{"symbol":"sh600519","code":"600519","name":"贵州茅台"},'
        '{"symbol":"sz159915","name":"创业板ETF"},'
        '{"symbol":"sh511990","name":"华宝添益"}]'
    )
    rows = parse_sina_hq_list(text)
    assert [row["symbol"] for row in rows] == ["600519.SH", "159915.SZ", "511990.SH"]
    kept = [row for row in rows if not is_cash_etf(row["symbol"], row["name"])]
    assert [row["symbol"] for row in kept] == ["600519.SH", "159915.SZ"]
    assert is_cash_etf("511880.SH", "货币ETF")

    us = parse_sina_us_daily(
        '[{"d":"2024-02-01","o":"10","h":"11","l":"9.5","c":"10.5","v":"1000","a":"10500"}]'
    )
    assert us[0]["close"] == 10.5
    assert us[0]["volume_shares"] == 1000
    assert us[0]["trade_date"] == START

    bars = parse_sina_kline_60m(
        '[{"day":"2024-02-01 10:30:00","open":"1","high":"1.1","low":"0.9","close":"1.05","volume":"10"}]',
        symbol="510300.SH",
    )
    assert bars[0]["symbol"] == "510300.SH"
    assert bars[0]["bar_time"] == "2024-02-01 10:30:00"

    nodes = extract_industry_nodes(
        [{"name": "行业", "children": [{"node": "new_bank", "name": "银行"}, ["new_food", "食品"]]}]
    )
    assert ("new_bank", "银行") in nodes
    assert ("new_food", "食品") in nodes

    cache = tmp_path / "industry_map.json"
    fetched_at = datetime.now(UTC).isoformat()
    cache.write_text(
        '{"fetched_at":"%s","map":{"600519.SH":["new_baijiu","白酒"]}}' % fetched_at,
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"cache hit should not call {request.url}")

    provider = SinaFreeProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), max_attempts=1)
    mapping = provider.fetch_industry_map(cache_path=cache)
    assert mapping["600519.SH"] == ("new_baijiu", "白酒")


def test_incremental_cache_merge_and_fetch_start(tmp_path) -> None:
    lake = QuantLake(tmp_path / "lake")
    old = pl.DataFrame(
        [
            _cache_row("600519.SH", "CN_A", START, 10.0, 10.0),
            _cache_row("600519.SH", "CN_A", D2, 10.0, 10.0),
        ]
    )
    merged, added = merge_daily_cache(lake, old)
    assert added == 2
    assert merged.height == 2

    fresh = pl.DataFrame(
        [
            _cache_row("600519.SH", "CN_A", D2, 11.0, 11.0),
            _cache_row("600519.SH", "CN_A", D3, 11.2, 11.2),
        ]
    )
    merged, added = merge_daily_cache(lake, fresh)
    assert added == 1
    assert merged.height == 3
    day2 = merged.filter(pl.col("trade_date") == D2)
    assert day2["close"][0] == pytest.approx(11.0)
    reloaded = pl.read_parquet(lake.root_dir / "raw" / "daily_bars_cache.parquet")
    assert reloaded.height == 3

    assert resolve_fetch_start(mode="full", start_date=START, cached_last=date(2024, 6, 1)) == date(2024, 1, 17)
    assert resolve_fetch_start(mode="incremental", start_date=START, cached_last=None) == date(2024, 1, 17)
    assert resolve_fetch_start(mode="incremental", start_date=START, cached_last=date(2024, 6, 1)) == date(2024, 5, 25)


def _financials() -> pl.DataFrame:
    good = {
        "fact_id": "edgar:0000320193:revenue:2023-12-31:v1:accn",
        "issuer_id": "CIK0000320193",
        "symbol": "AAPL",
        "market": "US_EQ",
        "metric_code": "revenue",
        "report_period_end": date(2023, 12, 31),
        "ann_date": date(2024, 2, 1),
        "published_at": datetime(2024, 2, 1, 21, 30, tzinfo=UTC),
        "first_seen_at": datetime(2024, 2, 1, 21, 30, tzinfo=UTC),
        "revision_seq": 1,
        "is_restated": False,
        "is_withdrawn": False,
        "value": 123.45,
        "currency": "USD",
        "source_id": "sec_edgar_xbrl",
        "quality_state": "observed",
    }
    bad = dict(good)
    bad["fact_id"] = "bad"
    bad["ann_date"] = date(2023, 1, 1)
    bad["published_at"] = datetime(2023, 1, 1, 21, 30, tzinfo=UTC)
    bad["first_seen_at"] = datetime(2023, 1, 1, 21, 30, tzinfo=UTC)
    return pl.DataFrame([good, bad])


def test_canonical_bundle_passes_qa_and_publish(tmp_path) -> None:
    rows = _moutai_rows()
    rows.extend(
        [
            _cache_row("000001.SZ", "CN_A", START, 15.0, 15.0, high=15.1, low=14.9),
            _cache_row("000001.SZ", "CN_A", D2, 15.1, 15.1, high=15.2, low=15.0),
            _cache_row("000040.SZ", "CN_A", START, 5.0, 5.0, high=5.05, low=4.95),
            _cache_row("000040.SZ", "CN_A", D2, 5.1, 5.1, high=5.15, low=5.0),
            _cache_row("510300.SH", "CN_A", START, 4.0, 4.0, high=4.02, low=3.98),
            _cache_row("510300.SH", "CN_A", D2, 4.01, 4.01, high=4.03, low=3.99),
            _cache_row("AAPL", "US_EQ", START, 180.0, 180.0, high=181.0, low=179.0),
            _cache_row("AAPL", "US_EQ", D2, 181.0, 181.0, high=182.0, low=180.0),
        ]
    )
    warnings: list[str] = []
    tables = build_canonical_tables(
        pl.DataFrame(rows),
        names={
            "600519.SH": "贵州茅台",
            "000001.SZ": "平安银行",
            "000040.SZ": "退市东旭",
            "510300.SH": "沪深300ETF",
            "AAPL": "Apple",
        },
        industries={"600519.SH": ("new_baijiu", "白酒"), "000001.SZ": ("new_bank", "银行"), "000040.SZ": ("new_elec", "电子")},
        groups={
            "CSI300": ["600519.SH"],
            "CSI500": ["000001.SZ", "000040.SZ"],
            "CN_ETF": ["510300.SH"],
            "US_CORE": ["AAPL"],
            "SP500_SAMPLE": ["AAPL"],
        },
        delisted_symbols={"000040.SZ"},
        financials=_financials(),
        start_date=START,
        end_date=D4,
        warnings=warnings,
    )
    assert tables["financial_fact"].height == 1
    assert "000040.SZ" not in tables["universe_member"].filter(pl.col("universe_id") == "CSI500")["symbol"].to_list()
    assert "000040.SZ" in tables["universe_member"].filter(pl.col("universe_id") == "CN_ALL")["symbol"].to_list()
    facts = filter_pit_financials(_financials())
    assert facts.height == 1

    as_of = datetime(2024, 2, 6, 8, 0, tzinfo=UTC)
    report = run_all_qa_checks(
        snapshot_id="unit",
        as_of=as_of,
        tables=tables,
        table_files={name: [] for name in CANONICAL_TABLES},
        manifest_sha256="0" * 64,
    )
    failed = [(check.check_id, check.detail) for check in report.checks if check.status != "pass"]
    assert not failed

    lake = QuantLake(tmp_path / "lake")
    snapshot = lake.publish_snapshot(
        snapshot_id="snap-free-unit",
        as_of=as_of,
        tables=tables,
        source_provenance=["tencent_free", "sina_free", "sec_edgar"],
        run_qa=True,
    )
    assert snapshot.qa_status == "pass"
    assert snapshot.delisted_count == 1


def test_prune_snapshots_and_disk_budget(tmp_path) -> None:
    lake = QuantLake(tmp_path / "lake")
    for index, day in enumerate((1, 2, 3, 4)):
        lake.publish_snapshot(
            snapshot_id=f"snap-t{index}",
            as_of=datetime(2024, 6, day, tzinfo=UTC),
            tables={name: pl.DataFrame({"x": [1]}) for name in CANONICAL_TABLES},
            markets=[Market.CN_A],
            run_qa=False,
        )
    removed = lake.prune_snapshots(retain_daily=2, retain_monthly=1)
    assert set(removed) == {"snap-t0", "snap-t1"}
    assert {snap.snapshot_id for snap in lake.list_snapshots()} == {"snap-t2", "snap-t3"}

    report = compute_disk_budget(lake)
    assert report.lake_root == str(lake.root_dir)
    assert report.snapshot_count == 2
    assert report.lake_size_mb > 0
    assert report.disk_free_gb > 0
    assert report.disk_total_gb >= report.disk_free_gb
    assert report.projected_annual_mb >= 0
    assert report.storage_tier == "ubuntu1_local"
    assert isinstance(report.within_budget, bool)
    assert "retain_daily=14" in report.retention_policy
    assert report.recommendation
