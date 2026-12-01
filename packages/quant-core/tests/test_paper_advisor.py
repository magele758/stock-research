"""Comprehensive unit tests for V5.0 Action Advisor (quant_core.paper.advisor)."""

from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest
from pydantic import ValidationError

from quant_core.paper.advisor import build_action_advisor
from quant_core.paper.engine import PaperTradingEngine
from quant_core.paper.ledger import PaperLedger
from quant_core.schemas import (
    ActionAdvisorResponse,
    ConsensusAllocationItem,
    MarketRegimeWeather,
    PaperDailyNavRecord,
    PaperDailySignalItem,
    PaperPositionRecord,
    PaperStrategySpec,
)
from quant_core.strategies.base import CausalStrategy, TargetAllocation


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _make_bar_row(
    symbol: str,
    day: date,
    close: float,
    *,
    pre_close: float | None = None,
    name: str | None = None,
    market: str = "CN_A",
    board: str = "MAIN",
    industry_l1: str = "银行",
    amount_ccy: float = 250_000_000.0,
    adj_factor: float = 1.0,
    up_limit: float | None = None,
    down_limit: float | None = None,
    is_suspended: bool = False,
) -> dict:
    prev = close if pre_close is None else pre_close
    vol = 0 if is_suspended else max(100, int(amount_ccy / max(close, 1e-6)))
    return {
        "listing_id": f"L-{symbol}",
        "symbol": symbol,
        "name": name or symbol,
        "market": market,
        "board": board,
        "trade_date": day,
        "open": close,
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
        "pre_close": prev,
        "vwap": close,
        "volume_shares": vol,
        "amount_ccy": 0.0 if is_suspended else amount_ccy,
        "adj_factor": adj_factor,
        "up_limit": prev * 1.10 if up_limit is None else up_limit,
        "down_limit": prev * 0.90 if down_limit is None else down_limit,
        "is_suspended": is_suspended,
        "is_st": False,
        "float_market_cap": 1.0e10,
        "industry_l1": industry_l1,
    }


def _build_series_bars(
    days: list[date],
    symbol: str,
    prices: list[float],
    *,
    name: str | None = None,
    board: str = "MAIN",
    industry_l1: str = "电子",
    amount_ccy: float = 300_000_000.0,
    adj_factor: float = 1.0,
    last_up_limit: float | None = None,
    last_suspended: bool = False,
) -> list[dict]:
    rows: list[dict] = []
    for idx, (day, px) in enumerate(zip(days, prices, strict=True)):
        pre = prices[idx - 1] if idx > 0 else px
        is_last = idx == len(days) - 1
        rows.append(
            _make_bar_row(
                symbol,
                day,
                px,
                pre_close=pre,
                name=name or symbol,
                board=board,
                industry_l1=industry_l1,
                amount_ccy=amount_ccy,
                adj_factor=adj_factor,
                up_limit=last_up_limit if is_last else None,
                is_suspended=last_suspended if is_last else False,
            )
        )
    return rows


def _make_market_panel(
    days: list[date],
    *,
    csi300_start: float,
    csi300_end: float,
    n_stocks: int = 20,
    bull_stock_ratio: float = 0.5,
    include_csi300: bool = True,
) -> pl.DataFrame:
    rows: list[dict] = []
    n = len(days)

    if include_csi300:
        csi_prices = [csi300_start * ((csi300_end / csi300_start) ** (i / max(n - 1, 1))) for i in range(n)]
        rows.extend(
            _build_series_bars(
                days,
                "510300.SH",
                csi_prices,
                name="沪深300ETF",
                board="ETF",
                industry_l1="ETF_BROAD",
                amount_ccy=4_500_000_000.0,
            )
        )

    bull_count = round(n_stocks * bull_stock_ratio)
    for i in range(n_stocks):
        sym = f"60{1000 + i:04d}.SH"
        if i < bull_count:
            # Steadily rising so final close > SMA60.
            px = [10.0 * (1.0 + 0.004 * t) for t in range(n)]
        else:
            # Steadily falling so final close < SMA60.
            px = [15.0 * (1.0 - 0.0035 * t) for t in range(n)]
        rows.extend(
            _build_series_bars(
                days,
                sym,
                px,
                name=f"样本股{i}",
                board="MAIN",
                industry_l1="工业",
                amount_ccy=180_000_000.0,
            )
        )
    return pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))


def _spec(strategy_id: str, name: str, *, active: bool = True, asset_class: str = "CN_MULTI") -> PaperStrategySpec:
    return PaperStrategySpec(
        strategy_id=strategy_id,
        name=name,
        family="test_family",
        description="advisor unit test strategy",
        universe_id="CN_A",
        asset_class=asset_class,  # type: ignore[arg-type]
        rebalance_cadence="5D",
        initial_capital=1_000_000.0,
        start_date=date(2026, 2, 2),
        active=active,
    )


def _nav(strategy_id: str, day: date, *, nav: float = 1_000_000.0, cash_pct: float = 0.0, pos_cnt: int = 1) -> PaperDailyNavRecord:
    cash = nav * cash_pct / 100.0
    mv = nav - cash
    return PaperDailyNavRecord(
        strategy_id=strategy_id,
        trade_date=day,
        nav=nav,
        cash=cash,
        market_value=mv,
        daily_pnl=0.0,
        daily_return_pct=0.0,
        cum_pnl=nav - 1_000_000.0,
        cum_return_pct=(nav / 1_000_000.0 - 1.0) * 100.0,
        drawdown_pct=0.0,
        positions_count=pos_cnt,
    )


def _pos(
    strategy_id: str,
    day: date,
    symbol: str,
    name: str,
    asset_type: str,
    weight_pct: float,
    close_price: float,
    *,
    nav: float = 1_000_000.0,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    score: float = 1.0,
) -> PaperPositionRecord:
    mv = nav * weight_pct / 100.0
    shares = max(100, int(mv / close_price // 100) * 100)
    return PaperPositionRecord(
        strategy_id=strategy_id,
        as_of_date=day,
        symbol=symbol,
        name=name,
        asset_type=asset_type,  # type: ignore[arg-type]
        shares=shares,
        avg_cost=close_price,
        close_price=close_price,
        prev_close=close_price,
        market_value=mv,
        weight_pct=weight_pct,
        daily_pnl=0.0,
        daily_return_pct=0.0,
        unrealized_pnl=0.0,
        unrealized_return_pct=0.0,
        entry_date=day - timedelta(days=5),
        holding_days=5,
        stop_loss_price=stop_loss,
        take_profit_price=take_profit,
        signal_score=score,
    )


def _sig(
    strategy_id: str,
    strategy_name: str,
    signal_date: date,
    exec_date: date,
    symbol: str,
    name: str,
    asset_type: str,
    action: str,
    target_weight_pct: float,
    current_weight_pct: float,
    ref_close: float,
    *,
    limit_guard: float | None = None,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    buyability: float = 99.0,
    adv_20d_mn: float = 200.0,
    score: float = 1.0,
) -> PaperDailySignalItem:
    return PaperDailySignalItem(
        strategy_id=strategy_id,
        strategy_name=strategy_name,
        signal_date=signal_date,
        expected_exec_date=exec_date,
        symbol=symbol,
        name=name,
        asset_type=asset_type,  # type: ignore[arg-type]
        action=action,  # type: ignore[arg-type]
        target_weight_pct=target_weight_pct,
        current_weight_pct=current_weight_pct,
        ref_close=ref_close,
        limit_guard_price=limit_guard,
        stop_loss_price=stop_loss,
        take_profit_price=take_profit,
        expected_buyability_pct=buyability,
        adv_20d_mn=adv_20d_mn,
        score=score,
    )


def test_empty_ledger_graceful_fallback(tmp_path: Path) -> None:
    ledger = PaperLedger(tmp_path / "empty.db")

    # Case 1: Empty ledger + empty bars.
    resp_empty = build_action_advisor(
        ledger=ledger,
        bars=pl.DataFrame(),
        snapshot_id="snap-empty",
        budget_cny=100_000.0,
    )
    assert isinstance(resp_empty, ActionAdvisorResponse)
    assert resp_empty.fresh_allocations == []
    assert resp_empty.tomorrow_orders == []
    assert resp_empty.cash_reserve_pct == pytest.approx(100.0)
    assert resp_empty.cash_reserve_cny == pytest.approx(100_000.0)
    assert resp_empty.next_exec_date > resp_empty.as_of_date
    assert resp_empty.weather.regime_label == "NEUTRAL"
    assert any("非投资建议" in w for w in resp_empty.risk_warnings)
    assert any("空账本" in w for w in resp_empty.risk_warnings)

    # Case 2: Empty ledger + bearish market bars (as_of_date inferred from bars).
    days = _weekdays(date(2026, 6, 1), 70)
    bars = _make_market_panel(days, csi300_start=4.5, csi300_end=3.9, bull_stock_ratio=0.25)
    resp_bear = build_action_advisor(
        ledger=ledger,
        bars=bars,
        snapshot_id="snap-bear",
        budget_cny=250_000.0,
    )
    assert resp_bear.as_of_date == days[-1]
    assert resp_bear.next_exec_date > days[-1]
    assert resp_bear.weather.regime_label in {"DEFENSIVE", "STRESS"}
    assert resp_bear.weather.csi300_trend_60d_pct < -10.0
    assert resp_bear.weather.breadth_above_ma60_pct == pytest.approx(25.0)
    assert resp_bear.cash_reserve_pct == pytest.approx(100.0)
    assert resp_bear.cash_reserve_cny == pytest.approx(250_000.0)


def test_multi_strategy_consensus_aggregation_and_buckets(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 7, 1), 70)
    as_of = days[-1]
    nxt = as_of + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)

    base_df = _make_market_panel(days, csi300_start=4.0, csi300_end=4.1, bull_stock_ratio=0.50)
    extra_rows: list[dict] = []
    extra_rows.extend(
        _build_series_bars(days, "511360.SH", [110.0 + 0.01 * i for i in range(len(days))], name="短融ETF海富通", board="ETF", industry_l1="ETF_BOND", amount_ccy=5_000_000_000.0)
    )
    extra_rows.extend(
        _build_series_bars(days, "512890.SH", [1.20 + 0.001 * i for i in range(len(days))], name="红利低波ETF", board="ETF", industry_l1="ETF_DIVIDEND", amount_ccy=800_000_000.0)
    )
    extra_rows.extend(
        _build_series_bars(days, "512070.SH", [0.80 + 0.001 * i for i in range(len(days))], name="证券保险ETF", board="ETF", industry_l1="ETF_SECTOR", amount_ccy=400_000_000.0)
    )
    extra_rows.extend(
        _build_series_bars(days, "300750.SZ", [200.0 + 0.2 * i for i in range(len(days))], name="宁德时代", board="CHINEXT", industry_l1="电力设备", amount_ccy=3_000_000_000.0)
    )
    extra_rows.extend(
        _build_series_bars(days, "600519.SH", [1500.0] * len(days), name="贵州茅台", board="MAIN", industry_l1="食品饮料", amount_ccy=4_000_000_000.0)
    )
    extra_rows.extend(
        _build_series_bars(days, "000001.SZ", [11.0] * len(days), name="平安银行", board="MAIN", industry_l1="银行", amount_ccy=1_000_000_000.0)
    )
    extra_rows.extend(
        _build_series_bars(days, "600000.SH", [9.0] * len(days), name="浦发银行", board="MAIN", industry_l1="银行", amount_ccy=600_000_000.0)
    )
    bars = pl.concat([base_df, pl.DataFrame(extra_rows).with_columns(pl.col("trade_date").cast(pl.Date))])

    ledger = PaperLedger(tmp_path / "consensus.db")
    # Strategy A: 40% 510300.SH, 60% 511360.SH
    s_a = _spec("strat_a", "宏观防御轮动")
    ledger.upsert_strategy(s_a)
    ledger.save_day_snapshot(
        nav=_nav("strat_a", as_of, cash_pct=0.0, pos_cnt=2),
        positions=[
            _pos("strat_a", as_of, "510300.SH", "沪深300ETF", "ETF", 40.0, 4.1),
            _pos("strat_a", as_of, "511360.SH", "短融ETF海富通", "ETF", 60.0, 110.69),
        ],
        orders=[],
        signals=[
            _sig("strat_a", s_a.name, as_of, nxt, "510300.SH", "沪深300ETF", "ETF", "HOLD", 40.0, 40.0, 4.1, score=1.5),
            _sig("strat_a", s_a.name, as_of, nxt, "511360.SH", "短融ETF海富通", "ETF", "HOLD", 60.0, 60.0, 110.69, score=0.5),
        ],
        state={},
    )

    # Strategy B: 60% 510300.SH, exits 600519.SH (SELL->0%), pending BUY 512890.SH (30%), 512070.SH (6%)
    s_b = _spec("strat_b", "多周期动量轮动")
    ledger.upsert_strategy(s_b)
    ledger.save_day_snapshot(
        nav=_nav("strat_b", as_of, cash_pct=20.0, pos_cnt=2),
        positions=[
            _pos("strat_b", as_of, "510300.SH", "沪深300ETF", "ETF", 60.0, 4.1),
            _pos("strat_b", as_of, "600519.SH", "贵州茅台", "STOCK", 20.0, 1500.0),
        ],
        orders=[],
        signals=[
            _sig("strat_b", s_b.name, as_of, nxt, "600519.SH", "贵州茅台", "STOCK", "SELL", 0.0, 20.0, 1500.0, score=-1.0),
            _sig("strat_b", s_b.name, as_of, nxt, "512890.SH", "红利低波ETF", "ETF", "BUY", 30.0, 0.0, 1.269, score=2.2),
            _sig("strat_b", s_b.name, as_of, nxt, "512070.SH", "证券保险ETF", "ETF", "BUY", 6.0, 0.0, 0.869, score=1.1),
        ],
        state={},
    )

    # Strategy C: 50% 511360.SH, 30% 300750.SZ, 3% 000001.SZ, 17% cash
    s_c = _spec("strat_c", "稳态连续趋势")
    ledger.upsert_strategy(s_c)
    ledger.save_day_snapshot(
        nav=_nav("strat_c", as_of, cash_pct=17.0, pos_cnt=3),
        positions=[
            _pos("strat_c", as_of, "511360.SH", "短融ETF海富通", "ETF", 50.0, 110.69),
            _pos("strat_c", as_of, "300750.SZ", "宁德时代", "STOCK", 30.0, 213.8),
            _pos("strat_c", as_of, "000001.SZ", "平安银行", "STOCK", 3.0, 11.0),
        ],
        orders=[],
        signals=[],
        state={},
    )

    # Inactive Strategy D (must be completely ignored)
    s_d = _spec("strat_d_paused", "已停用策略", active=False)
    ledger.upsert_strategy(s_d)
    ledger.save_day_snapshot(
        nav=_nav("strat_d_paused", as_of, cash_pct=0.0, pos_cnt=1),
        positions=[_pos("strat_d_paused", as_of, "600000.SH", "浦发银行", "STOCK", 100.0, 9.0)],
        orders=[],
        signals=[_sig("strat_d_paused", s_d.name, as_of, nxt, "600000.SH", "浦发银行", "STOCK", "BUY", 100.0, 0.0, 9.0)],
        state={},
    )

    resp = build_action_advisor(ledger, bars, snapshot_id="snap-test", budget_cny=300_000.0, as_of_date=as_of)
    by_sym = {item.symbol: item for item in resp.fresh_allocations}

    # Inactive strategy and full SELL exit excluded from fresh_allocations.
    assert "600000.SH" not in by_sym
    assert "600519.SH" not in by_sym

    # Exact ranks 1..N.
    assert [it.rank for it in resp.fresh_allocations] == list(range(1, len(resp.fresh_allocations) + 1))

    # 511360.SH: (60 + 50) / 3 = 36.67%, DEFENSIVE_CORE, 2 votes, stop_loss None.
    assert by_sym["511360.SH"].consensus_weight_pct == pytest.approx(36.67, abs=0.02)
    assert by_sym["511360.SH"].strategy_votes == 2
    assert set(by_sym["511360.SH"].supporting_strategies) == {"宏观防御轮动", "稳态连续趋势"}
    assert by_sym["511360.SH"].action_bucket == "DEFENSIVE_CORE"
    assert by_sym["511360.SH"].stop_loss_price is None

    # 510300.SH: (40 + 60) / 3 = 33.33%, CORE_BUY, 2 votes.
    assert by_sym["510300.SH"].consensus_weight_pct == pytest.approx(33.33, abs=0.02)
    assert by_sym["510300.SH"].strategy_votes == 2
    assert by_sym["510300.SH"].action_bucket == "CORE_BUY"
    assert by_sym["510300.SH"].stop_loss_price == pytest.approx(by_sym["510300.SH"].ref_close * 0.92, rel=1e-3)

    # 512890.SH: 30 / 3 = 10.0%, DEFENSIVE_CORE (dividend ETF).
    assert by_sym["512890.SH"].consensus_weight_pct == pytest.approx(10.0, abs=0.02)
    assert by_sym["512890.SH"].action_bucket == "DEFENSIVE_CORE"

    # 300750.SZ: 30 / 3 = 10.0%, CORE_BUY (>= 5.0%).
    assert by_sym["300750.SZ"].consensus_weight_pct == pytest.approx(10.0, abs=0.02)
    assert by_sym["300750.SZ"].action_bucket == "CORE_BUY"

    # 512070.SH: 6 / 3 = 2.0%, TACTICAL_BUY (1.5% <= w < 5.0%).
    assert by_sym["512070.SH"].consensus_weight_pct == pytest.approx(2.0, abs=0.02)
    assert by_sym["512070.SH"].action_bucket == "TACTICAL_BUY"

    # 000001.SZ: 3 / 3 = 1.0%, WATCH (< 1.5%).
    assert by_sym["000001.SZ"].consensus_weight_pct == pytest.approx(1.0, abs=0.02)
    assert by_sym["000001.SZ"].action_bucket == "WATCH"

    # Reconciliation: weights + cash_reserve_pct == 100.0%.
    total_w = sum(it.consensus_weight_pct for it in resp.fresh_allocations)
    assert total_w + resp.cash_reserve_pct == pytest.approx(100.0, abs=0.01)
    assert resp.cash_reserve_cny == pytest.approx(300_000.0 * resp.cash_reserve_pct / 100.0, abs=0.1)


def test_partial_sell_trim_retains_target_weight(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 8, 1), 30)
    as_of = days[-1]
    nxt = as_of + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)

    bars = pl.DataFrame(
        _build_series_bars(days, "512890.SH", [1.25] * len(days), name="红利低波ETF", board="ETF", industry_l1="ETF_DIVIDEND")
    ).with_columns(pl.col("trade_date").cast(pl.Date))

    ledger = PaperLedger(tmp_path / "trim.db")
    spec = _spec("strat_trim", "防御轮动")
    ledger.upsert_strategy(spec)
    ledger.save_day_snapshot(
        nav=_nav("strat_trim", as_of, cash_pct=79.0, pos_cnt=1),
        positions=[_pos("strat_trim", as_of, "512890.SH", "红利低波ETF", "ETF", 21.0, 1.25)],
        orders=[],
        signals=[_sig("strat_trim", spec.name, as_of, nxt, "512890.SH", "红利低波ETF", "ETF", "SELL", 20.5, 21.0, 1.25)],
        state={},
    )

    resp = build_action_advisor(ledger, bars, snapshot_id="snap-trim", budget_cny=100_000.0, as_of_date=as_of)
    assert len(resp.fresh_allocations) == 1
    assert resp.fresh_allocations[0].symbol == "512890.SH"
    assert resp.fresh_allocations[0].consensus_weight_pct == pytest.approx(20.5)
    assert len(resp.tomorrow_orders) == 1
    assert resp.tomorrow_orders[0].action == "SELL"


def test_ashare_100_share_lot_rounding_and_high_price_stock(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 8, 1), 30)
    as_of = days[-1]
    rows: list[dict] = []
    rows.extend(_build_series_bars(days, "511360.SH", [114.22] * len(days), name="短融ETF", board="ETF", industry_l1="ETF_BOND"))
    rows.extend(_build_series_bars(days, "510300.SH", [4.159] * len(days), name="沪深300ETF", board="ETF", industry_l1="ETF_BROAD"))
    rows.extend(_build_series_bars(days, "600519.SH", [1500.0] * len(days), name="贵州茅台", board="MAIN", industry_l1="食品饮料"))
    bars = pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))

    ledger = PaperLedger(tmp_path / "lots.db")
    spec = _spec("strat_lot", "整手测试策略")
    ledger.upsert_strategy(spec)
    ledger.save_day_snapshot(
        nav=_nav("strat_lot", as_of, cash_pct=15.0, pos_cnt=3),
        positions=[
            _pos("strat_lot", as_of, "511360.SH", "短融ETF", "ETF", 40.0, 114.22),
            _pos("strat_lot", as_of, "510300.SH", "沪深300ETF", "ETF", 35.0, 4.159),
            _pos("strat_lot", as_of, "600519.SH", "贵州茅台", "STOCK", 10.0, 1500.0),
        ],
        orders=[],
        signals=[],
        state={},
    )

    for budget in (100_000.0, 500_000.0):
        resp = build_action_advisor(ledger, bars, snapshot_id="snap-lot", budget_cny=budget, as_of_date=as_of)
        by_sym = {it.symbol: it for it in resp.fresh_allocations}
        for it in resp.fresh_allocations:
            assert it.suggested_shares % 100 == 0
            assert it.suggested_shares >= 0
            assert it.suggested_shares * it.ref_close <= it.suggested_amount_cny + 1e-6
            assert (it.suggested_shares + 100) * it.ref_close > it.suggested_amount_cny - 1e-6

        # 511360.SH at ¥100k: 40% = ¥40,000 / 114.22 = 350.2 -> 300 shares.
        if budget == 100_000.0:
            assert by_sym["511360.SH"].suggested_shares == 300
            assert by_sym["510300.SH"].suggested_shares == math.floor((35_000.0 / 4.159) / 100) * 100
            # 600519.SH: 10% of ¥100k = ¥10,000 < 100 * ¥1500 (¥150,000) -> 0 shares.
            assert by_sym["600519.SH"].suggested_shares == 0
            assert "不足1手" in by_sym["600519.SH"].plain_rationale
            assert any("100股(1手)" in w for w in resp.risk_warnings)


def test_adv_20d_mn_units_and_price_guard_defaults(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 8, 1), 30)
    as_of = days[-1]
    nxt = as_of + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)

    rows: list[dict] = []
    # 250M CNY daily turnover -> adv_20d_mn MUST be 250.0 (not 250_000_000.0!).
    rows.extend(_build_series_bars(days, "510300.SH", [4.0] * len(days), name="沪深300ETF", board="ETF", industry_l1="ETF_BROAD", amount_ccy=250_000_000.0))
    rows.extend(_build_series_bars(days, "600036.SH", [40.0] * len(days), name="招商银行", board="MAIN", industry_l1="银行", amount_ccy=500_000_000.0))
    rows.extend(_build_series_bars(days, "511010.SH", [130.0] * len(days), name="国债ETF", board="ETF", industry_l1="ETF_BOND", amount_ccy=1_200_000_000.0))
    bars = pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))

    ledger = PaperLedger(tmp_path / "units.db")
    spec = _spec("strat_units", "单位校验策略")
    ledger.upsert_strategy(spec)
    ledger.save_day_snapshot(
        nav=_nav("strat_units", as_of, cash_pct=10.0, pos_cnt=3),
        positions=[
            _pos("strat_units", as_of, "510300.SH", "沪深300ETF", "ETF", 30.0, 4.0),
            _pos("strat_units", as_of, "600036.SH", "招商银行", "STOCK", 30.0, 40.0),
            _pos("strat_units", as_of, "511010.SH", "国债ETF", "ETF", 30.0, 130.0),
        ],
        orders=[],
        signals=[
            # Signal intentionally embeds raw CNY in adv_20d_mn (reproducing engine.py unit bug)
            # and leaves limit_guard=None on 600036.SH while setting explicit limit_guard on 510300.SH.
            _sig("strat_units", spec.name, as_of, nxt, "510300.SH", "沪深300ETF", "ETF", "BUY", 30.0, 20.0, 4.0, limit_guard=4.08, adv_20d_mn=250_000_000.0),
            _sig("strat_units", spec.name, as_of, nxt, "600036.SH", "招商银行", "STOCK", "BUY", 30.0, 20.0, 40.0, limit_guard=None, adv_20d_mn=500_000_000.0),
            _sig("strat_units", spec.name, as_of, nxt, "511010.SH", "国债ETF", "ETF", "HOLD", 30.0, 30.0, 130.0, limit_guard=None, adv_20d_mn=1_200_000_000.0),
        ],
        state={},
    )

    resp = build_action_advisor(ledger, bars, snapshot_id="snap-units", budget_cny=100_000.0, as_of_date=as_of)
    by_sym = {it.symbol: it for it in resp.fresh_allocations}

    assert by_sym["510300.SH"].adv_20d_mn == pytest.approx(250.0)
    assert by_sym["600036.SH"].adv_20d_mn == pytest.approx(500.0)
    assert by_sym["511010.SH"].adv_20d_mn == pytest.approx(1200.0)

    # tomorrow_orders also normalized to million CNY.
    order_by_sym = {o.symbol: o for o in resp.tomorrow_orders}
    assert order_by_sym["510300.SH"].adv_20d_mn == pytest.approx(250.0)
    assert order_by_sym["600036.SH"].adv_20d_mn == pytest.approx(500.0)

    # Limit guards: explicit on 510300.SH; default 1.035 on STOCK 600036.SH; default 1.025 on ETF 511010.SH.
    assert by_sym["510300.SH"].limit_guard_price == pytest.approx(4.08)
    assert by_sym["600036.SH"].limit_guard_price == pytest.approx(40.0 * 1.035)
    assert by_sym["511010.SH"].limit_guard_price == pytest.approx(130.0 * 1.025)

    # Stop losses: None for bond ETF; ref * 0.92 for equity ETF & stock.
    assert by_sym["511010.SH"].stop_loss_price is None
    assert by_sym["510300.SH"].stop_loss_price == pytest.approx(4.0 * 0.92)
    assert by_sym["600036.SH"].stop_loss_price == pytest.approx(40.0 * 0.92)


def test_weather_regimes_stress_defensive_neutral_risk_on(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 6, 1), 70)
    as_of = days[-1]

    scenarios = [
        # (name, csi_start, csi_end, bull_ratio, bond_pct, cash_pct, expected_regime)
        ("stress", 5.0, 3.9, 0.15, 70.0, 20.0, "STRESS"),
        ("defensive", 4.5, 4.1, 0.35, 50.0, 10.0, "DEFENSIVE"),
        ("neutral", 4.0, 4.05, 0.50, 10.0, 10.0, "NEUTRAL"),
        ("risk_on", 3.8, 4.4, 0.80, 0.0, 5.0, "RISK_ON"),
    ]

    budgets: dict[str, float] = {}
    for label, c_start, c_end, bull_ratio, bond_pct, cash_pct, expected in scenarios:
        bars = _make_market_panel(days, csi300_start=c_start, csi300_end=c_end, bull_stock_ratio=bull_ratio)
        bond_rows = _build_series_bars(days, "511360.SH", [110.0] * len(days), name="短融ETF", board="ETF", industry_l1="ETF_BOND")
        bars = pl.concat([bars, pl.DataFrame(bond_rows).with_columns(pl.col("trade_date").cast(pl.Date))])

        ledger = PaperLedger(tmp_path / f"{label}.db")
        spec = _spec(f"s_{label}", f"策略_{label}")
        ledger.upsert_strategy(spec)
        positions: list[PaperPositionRecord] = []
        if bond_pct > 0:
            positions.append(_pos(spec.strategy_id, as_of, "511360.SH", "短融ETF", "ETF", bond_pct, 110.0))
        eq_pct = max(0.0, 100.0 - bond_pct - cash_pct)
        if eq_pct > 0:
            positions.append(_pos(spec.strategy_id, as_of, "510300.SH", "沪深300ETF", "ETF", eq_pct, c_end))
        ledger.save_day_snapshot(
            nav=_nav(spec.strategy_id, as_of, cash_pct=cash_pct, pos_cnt=len(positions)),
            positions=positions,
            orders=[],
            signals=[],
            state={},
        )

        resp = build_action_advisor(ledger, bars, snapshot_id=f"snap-{label}", budget_cny=100_000.0, as_of_date=as_of)
        w = resp.weather
        assert w.regime_label == expected, f"{label}: got {w.regime_label}, weather={w}"
        assert 0.0 <= w.risk_budget_pct <= 100.0
        assert w.defensive_allocation_pct == pytest.approx(bond_pct + cash_pct, abs=0.1)
        assert f"{w.csi300_trend_60d_pct:+.2f}%" in w.rationale
        assert f"{w.breadth_above_ma60_pct:.1f}%" in w.rationale
        assert f"{w.defensive_allocation_pct:.1f}%" in w.rationale
        budgets[expected] = w.risk_budget_pct

    assert budgets["STRESS"] < budgets["DEFENSIVE"] < budgets["NEUTRAL"] < budgets["RISK_ON"]


def test_weather_broad_market_fallback_without_510300(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 6, 1), 70)
    as_of = days[-1]
    bars = _make_market_panel(days, csi300_start=4.0, csi300_end=4.8, bull_stock_ratio=0.85, include_csi300=False)

    ledger = PaperLedger(tmp_path / "fallback.db")
    resp = build_action_advisor(ledger, bars, snapshot_id="snap-fb", budget_cny=100_000.0, as_of_date=as_of)
    assert resp.weather.csi300_trend_60d_pct > 5.0
    assert resp.weather.breadth_above_ma60_pct == pytest.approx(85.0)
    assert resp.weather.regime_label == "RISK_ON"
    assert "全市场等权基准" in resp.weather.rationale


def test_tomorrow_orders_priority_and_non_rebalance_hold_fallback(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 8, 1), 25)
    as_of = days[-1]
    nxt = as_of + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)

    rows: list[dict] = []
    for sym, px in (("510300.SH", 4.0), ("512800.SH", 1.1), ("511360.SH", 110.0), ("515450.SH", 1.3)):
        rows.extend(_build_series_bars(days, sym, [px] * len(days), name=sym, board="ETF", industry_l1="ETF_BROAD"))
    bars = pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))

    # Case 1: Rebalance day with BUY, SELL, and HOLD -> BUY before SELL, no HOLD.
    ledger1 = PaperLedger(tmp_path / "rebal.db")
    s1 = _spec("s_rebal", "调仓日策略")
    ledger1.upsert_strategy(s1)
    ledger1.save_day_snapshot(
        nav=_nav("s_rebal", as_of, cash_pct=10.0, pos_cnt=2),
        positions=[
            _pos("s_rebal", as_of, "511360.SH", "短融ETF", "ETF", 50.0, 110.0),
            _pos("s_rebal", as_of, "515450.SH", "红利低波50", "ETF", 40.0, 1.3),
        ],
        orders=[],
        signals=[
            _sig("s_rebal", s1.name, as_of, nxt, "515450.SH", "红利低波50", "ETF", "SELL", 0.0, 40.0, 1.3),
            _sig("s_rebal", s1.name, as_of, nxt, "510300.SH", "沪深300ETF", "ETF", "BUY", 35.0, 0.0, 4.0),
            _sig("s_rebal", s1.name, as_of, nxt, "511360.SH", "短融ETF", "ETF", "HOLD", 50.0, 50.0, 110.0),
        ],
        state={},
    )
    resp1 = build_action_advisor(ledger1, bars, snapshot_id="snap-r", budget_cny=100_000.0, as_of_date=as_of)
    assert [o.action for o in resp1.tomorrow_orders] == ["BUY", "SELL"]
    assert [o.symbol for o in resp1.tomorrow_orders] == ["510300.SH", "515450.SH"]

    # Case 2: Non-rebalance day with ONLY HOLD -> top-weight HOLD positions returned.
    ledger2 = PaperLedger(tmp_path / "nonrebal.db")
    s2 = _spec("s_hold", "非调仓日策略")
    ledger2.upsert_strategy(s2)
    ledger2.save_day_snapshot(
        nav=_nav("s_hold", as_of, cash_pct=0.0, pos_cnt=3),
        positions=[
            _pos("s_hold", as_of, "510300.SH", "沪深300ETF", "ETF", 20.0, 4.0),
            _pos("s_hold", as_of, "512800.SH", "银行ETF", "ETF", 30.0, 1.1),
            _pos("s_hold", as_of, "511360.SH", "短融ETF", "ETF", 50.0, 110.0),
        ],
        orders=[],
        signals=[
            _sig("s_hold", s2.name, as_of, nxt, "510300.SH", "沪深300ETF", "ETF", "HOLD", 20.0, 20.0, 4.0),
            _sig("s_hold", s2.name, as_of, nxt, "512800.SH", "银行ETF", "ETF", "HOLD", 30.0, 30.0, 1.1),
            _sig("s_hold", s2.name, as_of, nxt, "511360.SH", "短融ETF", "ETF", "HOLD", 50.0, 50.0, 110.0),
        ],
        state={},
    )
    resp2 = build_action_advisor(ledger2, bars, snapshot_id="snap-h", budget_cny=100_000.0, as_of_date=as_of, max_items=2)
    assert len(resp2.tomorrow_orders) == 2
    assert all(o.action == "HOLD" for o in resp2.tomorrow_orders)
    assert [o.symbol for o in resp2.tomorrow_orders] == ["511360.SH", "512800.SH"]


def test_strict_causality_prefix_invariance(tmp_path: Path) -> None:
    all_days = _weekdays(date(2026, 5, 1), 80)
    cutoff = all_days[64]
    prefix_days = all_days[:65]
    future_days = all_days[65:]

    prefix_bars = _make_market_panel(prefix_days, csi300_start=4.2, csi300_end=3.9, bull_stock_ratio=0.35)
    # Append extreme future shock AFTER cutoff that would radically alter trend/breadth if leaked!
    future_rows: list[dict] = []
    future_rows.extend(_build_series_bars(future_days, "510300.SH", [12.0] * len(future_days), name="沪深300ETF", board="ETF", industry_l1="ETF_BROAD"))
    for i in range(20):
        future_rows.extend(_build_series_bars(future_days, f"60{1000 + i:04d}.SH", [100.0] * len(future_days), name=f"样本股{i}"))
    full_bars = pl.concat([prefix_bars, pl.DataFrame(future_rows).with_columns(pl.col("trade_date").cast(pl.Date))])

    ledger = PaperLedger(tmp_path / "causal.db")
    spec = _spec("s_causal", "因果测试策略")
    ledger.upsert_strategy(spec)
    ledger.save_day_snapshot(
        nav=_nav("s_causal", cutoff, cash_pct=40.0, pos_cnt=1),
        positions=[_pos("s_causal", cutoff, "510300.SH", "沪深300ETF", "ETF", 60.0, 3.9)],
        orders=[],
        signals=[],
        state={},
    )

    resp_prefix = build_action_advisor(ledger, prefix_bars, snapshot_id="snap-c", budget_cny=100_000.0, as_of_date=cutoff)
    resp_full = build_action_advisor(ledger, full_bars, snapshot_id="snap-c", budget_cny=100_000.0, as_of_date=cutoff)
    assert resp_prefix.model_dump() == resp_full.model_dump()


def test_risk_warnings_illiquid_high_vol_limit_up_and_strict_schema(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 8, 1), 30)
    as_of = days[-1]

    # High-vol alternating ±5% stock + illiquid + limit-up on final day.
    wild_prices = [20.0 * (1.05 if i % 2 == 0 else 0.95) for i in range(len(days))]
    wild_prices[-1] = round(wild_prices[-2] * 1.10, 4)  # hit +10% up_limit on last day!

    rows = _build_series_bars(
        days,
        "300999.SZ",
        wild_prices,
        name="高波小盘股",
        board="CHINEXT",
        industry_l1="传媒",
        amount_ccy=12_000_000.0,  # 12M CNY (< 50M illiquid)
        last_up_limit=wild_prices[-1],
    )
    bars = pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))

    ledger = PaperLedger(tmp_path / "risks.db")
    spec = _spec("s_risk", "高波测试策略")
    ledger.upsert_strategy(spec)
    ledger.save_day_snapshot(
        nav=_nav("s_risk", as_of, cash_pct=20.0, pos_cnt=1),
        positions=[_pos("s_risk", as_of, "300999.SZ", "高波小盘股", "STOCK", 80.0, wild_prices[-1])],
        orders=[],
        signals=[],
        state={},
    )

    resp = build_action_advisor(ledger, bars, snapshot_id="snap-risk", budget_cny=100_000.0, as_of_date=as_of)
    item = resp.fresh_allocations[0]
    assert item.adv_20d_mn == pytest.approx(12.0)
    assert item.expected_buyability_pct == pytest.approx(0.0)
    assert any("非投资建议" in w for w in resp.risk_warnings)
    assert any("T+1" in w for w in resp.risk_warnings)
    assert any("低流动性" in w for w in resp.risk_warnings)
    assert any("可买性" in w for w in resp.risk_warnings)
    assert any("高波动" in w for w in resp.risk_warnings)

    # Strict Pydantic JSON round-trip and extra="forbid" enforcement.
    reloaded = ActionAdvisorResponse.model_validate_json(resp.model_dump_json())
    assert reloaded == resp

    with pytest.raises(ValidationError):
        MarketRegimeWeather(**{**resp.weather.model_dump(), "unexpected_field": 1})
    with pytest.raises(ValidationError):
        ConsensusAllocationItem(**{**item.model_dump(), "unexpected_field": 1})
    with pytest.raises(ValidationError):
        ActionAdvisorResponse(**{**resp.model_dump(), "unexpected_field": 1})


class _FixedTargetsStrategy(CausalStrategy):
    strategy_id = "fixed_e2e"
    name = "端到端联调策略"
    family = "test"
    description = "e2e"
    universe_id = "u"
    asset_class = "CN_MULTI"
    rebalance_cadence = "1D"

    def __init__(self, targets: list[TargetAllocation]) -> None:
        super().__init__(params={"rebalance_every_n_days": 1})
        self._targets = targets

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        return True

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        return list(self._targets)


def test_end_to_end_with_paper_trading_engine(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 9, 1), 25)
    rows: list[dict] = []
    rows.extend(_build_series_bars(days, "511360.SH", [112.0 + 0.01 * i for i in range(len(days))], name="短融ETF海富通", board="ETF", industry_l1="ETF_BOND", amount_ccy=4_000_000_000.0))
    rows.extend(_build_series_bars(days, "510300.SH", [4.2 - 0.01 * i for i in range(len(days))], name="沪深300ETF", board="ETF", industry_l1="ETF_BROAD", amount_ccy=3_500_000_000.0))
    rows.extend(_build_series_bars(days, "600036.SH", [38.0 + 0.05 * i for i in range(len(days))], name="招商银行", board="MAIN", industry_l1="银行", amount_ccy=800_000_000.0))
    bars = pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))

    ledger = PaperLedger(tmp_path / "e2e.db")
    spec1 = PaperStrategySpec(
        strategy_id="e2e_def",
        name="宏观防御ETF",
        family="defensive",
        description="e2e def",
        universe_id="u",
        asset_class="CN_ETF",
        rebalance_cadence="1D",
        initial_capital=1_000_000.0,
        start_date=days[1],
    )
    strat1 = _FixedTargetsStrategy(
        [
            TargetAllocation(symbol="511360.SH", target_weight=0.75, asset_type="ETF", score=1.2, rationale="短融防守"),
            TargetAllocation(symbol="510300.SH", target_weight=0.20, asset_type="ETF", score=0.6, rationale="宽基底仓"),
        ]
    )
    spec2 = PaperStrategySpec(
        strategy_id="e2e_eq",
        name="价值蓝筹精选",
        family="equity",
        description="e2e eq",
        universe_id="u",
        asset_class="CN_MULTI",
        rebalance_cadence="1D",
        initial_capital=1_000_000.0,
        start_date=days[1],
    )
    strat2 = _FixedTargetsStrategy(
        [
            TargetAllocation(symbol="510300.SH", target_weight=0.50, asset_type="ETF", score=1.4, rationale="蓝筹核心"),
            TargetAllocation(symbol="600036.SH", target_weight=0.40, asset_type="STOCK", score=1.8, stop_loss_pct=0.08, rationale="银行红利"),
        ]
    )

    PaperTradingEngine(ledger).run_backfill_or_step(
        [(spec1, strat1), (spec2, strat2)],
        {"u": bars},
        start_date=days[1],
        end_date=days[-1],
    )

    resp = build_action_advisor(ledger, bars, snapshot_id="snap-e2e", budget_cny=200_000.0)
    assert resp.as_of_date == days[-1]
    assert len(resp.fresh_allocations) == 3
    by_sym = {it.symbol: it for it in resp.fresh_allocations}

    # Engine stored raw CNY in signal.adv_20d_mn; advisor MUST convert cleanly to million CNY.
    assert by_sym["511360.SH"].adv_20d_mn == pytest.approx(4000.0, rel=1e-2)
    assert by_sym["510300.SH"].adv_20d_mn == pytest.approx(3500.0, rel=1e-2)
    assert by_sym["600036.SH"].adv_20d_mn == pytest.approx(800.0, rel=1e-2)
    assert by_sym["510300.SH"].strategy_votes == 2
    assert by_sym["510300.SH"].action_bucket == "CORE_BUY"
    assert by_sym["511360.SH"].action_bucket == "DEFENSIVE_CORE"
    assert by_sym["511360.SH"].stop_loss_price is None
    assert by_sym["600036.SH"].stop_loss_price is not None
    assert resp.summary_headline
    assert all(it.plain_rationale for it in resp.fresh_allocations)


def test_minimal_bars_schema_and_boundary_inputs(tmp_path: Path) -> None:
    days = _weekdays(date(2026, 9, 1), 30)
    as_of = days[-1]
    # Minimal columns only (symbol, string trade_date, close) — no board/market/industry_l1/amount_ccy/adj_factor.
    rows = [{"symbol": "510300.SH", "trade_date": d.isoformat(), "close": 4.0 + 0.01 * i} for i, d in enumerate(days)]
    rows.extend({"symbol": "600519.SH", "trade_date": d.isoformat(), "close": 1400.0 + 1.0 * i} for i, d in enumerate(days))
    minimal_bars = pl.DataFrame(rows)

    ledger = PaperLedger(tmp_path / "min.db")
    spec = _spec("s_min", "极简字段策略")
    ledger.upsert_strategy(spec)
    ledger.save_day_snapshot(
        nav=_nav("s_min", as_of, cash_pct=20.0, pos_cnt=2),
        positions=[
            _pos("s_min", as_of, "510300.SH", "沪深300ETF", "ETF", 50.0, 4.29),
            _pos("s_min", as_of, "600519.SH", "贵州茅台", "STOCK", 30.0, 1429.0),
        ],
        orders=[],
        signals=[],
        state={},
    )

    resp_zero_budget = build_action_advisor(ledger, minimal_bars, snapshot_id="snap-min", budget_cny=0.0, as_of_date=as_of)
    assert resp_zero_budget.budget_cny == 0.0
    assert all(it.suggested_amount_cny == 0.0 and it.suggested_shares == 0 for it in resp_zero_budget.fresh_allocations)
    assert resp_zero_budget.cash_reserve_cny == 0.0
    assert resp_zero_budget.cash_reserve_pct == pytest.approx(20.0)

    resp_zero_items = build_action_advisor(ledger, minimal_bars, snapshot_id="snap-min", budget_cny=100_000.0, as_of_date=as_of, max_items=0)
    assert resp_zero_items.fresh_allocations == []
    assert resp_zero_items.tomorrow_orders == []
    assert resp_zero_items.cash_reserve_pct == pytest.approx(100.0)
    assert resp_zero_items.cash_reserve_cny == pytest.approx(100_000.0)

