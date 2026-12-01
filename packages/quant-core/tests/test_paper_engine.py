"""Zero-lookahead paper engine: T+1, limits, fees, dividends, resume parity, rankings."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from quant_core.paper import PaperLedger, PaperTradingEngine, build_pnl_rankings
from quant_core.schemas import (
    PaperDashboardResponse,
    PaperPositionRecord,
    PaperStrategyOverview,
    PaperStrategySpec,
)
from quant_core.strategies.base import CausalStrategy, TargetAllocation

D0 = date(2026, 2, 2)


def weekdays(start: date, count: int) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def make_spec(
    strategy_id: str,
    *,
    universe: str = "u",
    capital: float = 1_000_000.0,
    start: date | None = None,
    asset_class: str = "CN_MULTI",
    name: str | None = None,
) -> PaperStrategySpec:
    return PaperStrategySpec(
        strategy_id=strategy_id,
        name=name or strategy_id,
        family="test",
        description="paper engine self-check",
        universe_id=universe,
        asset_class=asset_class,  # type: ignore[arg-type]
        rebalance_cadence="1D",
        initial_capital=capital,
        start_date=start or weekdays(D0, 2)[1],
    )


class ScriptedStrategy(CausalStrategy):
    """Targets keyed only by as_of date. Rebalance days are an explicit set."""

    strategy_id = "scripted"
    name = "Scripted"
    family = "test"
    description = "deterministic targets"
    universe_id = "u"
    asset_class = "CN_MULTI"
    rebalance_cadence = "1D"

    def __init__(
        self,
        targets_by_date: dict[date, list[TargetAllocation]],
        rebalance_on: set[date] | None = None,
    ) -> None:
        super().__init__(params={"rebalance_every_n_days": 10_000})
        self.targets_by_date = targets_by_date
        self.rebalance_on = set(rebalance_on or [])
        self.seen: list[date] = []

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        return trading_dates[idx] in self.rebalance_on

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        if bars.height:
            latest = bars.select(pl.col("trade_date").max()).item()
            if hasattr(latest, "date"):
                latest = latest.date()
            assert latest <= as_of_date
        for weight in (current_weights or {}).values():
            assert 0.0 <= weight <= 1.0 + 1e-9
        self.seen.append(as_of_date)
        return list(self.targets_by_date.get(as_of_date, []))


def target(
    symbol: str,
    weight: float,
    asset: str,
    score: float = 1.0,
    *,
    guard: float = 0.025,
    stop: float | None = None,
    take: float | None = None,
) -> TargetAllocation:
    return TargetAllocation(
        symbol=symbol,
        target_weight=weight,
        asset_type=asset,  # type: ignore[arg-type]
        score=score,
        limit_guard_pct=guard,
        stop_loss_pct=stop,
        take_profit_pct=take,
        indicators={"score": float(score)},
        rationale="scripted",
    )


def bar(
    symbol: str,
    day: date,
    *,
    open_: float,
    high: float,
    low: float,
    close: float,
    pre_close: float,
    asset: str = "ETF",
    name: str | None = None,
    volume: float = 1e8,
    adj: float = 1.0,
    up: float | None = None,
    down: float | None = None,
    suspended: bool = False,
) -> dict:
    vol = 0.0 if suspended else volume
    return {
        "symbol": symbol,
        "name": name or symbol,
        "market": "SH",
        "board": "ETF" if asset == "ETF" else "MAIN",
        "trade_date": day,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "pre_close": pre_close,
        "vwap": (open_ + close) / 2.0,
        "volume_shares": vol,
        "amount_ccy": vol * close,
        "adj_factor": adj,
        "up_limit": pre_close * 1.10 if up is None else up,
        "down_limit": pre_close * 0.90 if down is None else down,
        "is_suspended": suspended,
        "is_st": False,
        "float_market_cap": 1.0e10,
        "industry_l1": "test",
    }


def frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows).with_columns(pl.col("trade_date").cast(pl.Date))


def flat(symbol: str, day: date, px: float, **kwargs) -> dict:
    return bar(symbol, day, open_=px, high=px * 1.01, low=px * 0.99, close=px, pre_close=px, **kwargs)


def run_engine(
    db: Path,
    strategies: list[tuple[PaperStrategySpec, CausalStrategy]],
    bars_by_universe: dict[str, pl.DataFrame],
    *,
    start: date,
    end: date | None = None,
    reset: bool = False,
) -> PaperLedger:
    ledger = PaperLedger(db)
    PaperTradingEngine(ledger).run_backfill_or_step(
        strategies,
        bars_by_universe,
        start_date=start,
        end_date=end,
        reset=reset,
    )
    return ledger


def patch_entry(db: Path, strategy_id: str, symbol: str, entry: date) -> None:
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT state_json FROM paper_state WHERE strategy_id=?", (strategy_id,)).fetchone()
    state = json.loads(row[0])
    state["positions"][symbol]["entry_date"] = entry.isoformat()
    conn.execute(
        "UPDATE paper_state SET state_json=? WHERE strategy_id=?",
        (json.dumps(state, sort_keys=True, separators=(",", ":")), strategy_id),
    )
    conn.commit()
    conn.close()


def test_t1_lock_is_terminal_and_wal(tmp_path: Path) -> None:
    days = weekdays(D0, 4)
    d0, d1, d2, d3 = days
    symbol = "510300"
    bars = frame(
        [
            flat(symbol, d0, 10.0, asset="ETF"),
            flat(symbol, d1, 10.0, asset="ETF"),
            flat(symbol, d2, 10.0, asset="ETF"),
            flat(symbol, d3, 10.0, asset="ETF"),
        ]
    )
    spec = make_spec("t1", start=d1, asset_class="CN_ETF")
    strategy = ScriptedStrategy(
        {d0: [target(symbol, 0.4, "ETF", score=2.0)], d1: []},
        rebalance_on={d1},
    )
    db = tmp_path / "t1.db"
    ledger = run_engine(db, [(spec, strategy)], {"u": bars}, start=d1, end=d1)
    mode = sqlite3.connect(db).execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"
    state = ledger.load_state("t1")
    assert state is not None
    assert any(row["side"] == "SELL" for row in state["pending"])
    held = state["positions"][symbol]["shares"]
    assert held >= 100
    patch_entry(db, "t1", symbol, d2)

    strategy2 = ScriptedStrategy({d0: [target(symbol, 0.4, "ETF")], d1: []}, rebalance_on={d1})
    ledger = run_engine(db, [(spec, strategy2)], {"u": bars}, start=d1, end=d2)
    detail = ledger.get_strategy_detail("t1")
    skipped = [row for row in detail.orders if row.exec_date == d2 and row.side == "SELL"]
    assert len(skipped) == 1
    assert skipped[0].status == "SKIPPED_T1"
    assert skipped[0].filled_shares == 0
    assert detail.positions[0].symbol == symbol
    assert detail.positions[0].shares == held

    strategy3 = ScriptedStrategy({d0: [target(symbol, 0.4, "ETF")], d1: []}, rebalance_on={d1})
    ledger = run_engine(db, [(spec, strategy3)], {"u": bars}, start=d1, end=d3)
    detail = ledger.get_strategy_detail("t1")
    assert [row for row in detail.orders if row.exec_date == d3 and row.side == "SELL"] == []
    assert detail.positions[0].shares == held


def test_limit_up_unbuyable_and_buy_fill_rate(tmp_path: Path) -> None:
    d0, d1 = weekdays(D0, 2)
    bars = frame(
        [
            flat("UP", d0, 10.0, asset="ETF", name="Up"),
            bar(
                "UP",
                d1,
                open_=11.0,
                high=11.0,
                low=11.0,
                close=11.0,
                pre_close=10.0,
                asset="ETF",
                name="Up",
                up=11.0,
                down=9.0,
            ),
            flat("OK", d0, 10.0, asset="ETF", name="Ok"),
            flat("OK", d1, 10.0, asset="ETF", name="Ok", up=12.0, down=8.0),
        ]
    )
    spec = make_spec("limits", start=d1, asset_class="CN_ETF")
    strategy = ScriptedStrategy(
        {
            d0: [
                target("UP", 0.4, "ETF", score=5.0),
                target("OK", 0.4, "ETF", score=1.0),
            ]
        }
    )
    ledger = run_engine(tmp_path / "lim.db", [(spec, strategy)], {"u": bars}, start=d1, end=d1)
    detail = ledger.get_strategy_detail("limits")
    by_symbol = {row.symbol: row for row in detail.orders if row.side == "BUY"}
    assert by_symbol["UP"].status == "REJECTED_LIMIT_UP"
    assert by_symbol["UP"].filled_shares == 0
    assert by_symbol["OK"].status == "FILLED"
    assert by_symbol["OK"].filled_shares == by_symbol["OK"].target_shares == by_symbol["UP"].target_shares
    rate = by_symbol["OK"].filled_shares / (by_symbol["UP"].target_shares + by_symbol["OK"].target_shares) * 100.0
    assert detail.nav_series[-1].buy_fill_rate_pct == pytest.approx(rate)
    assert detail.overview.buy_fill_rate_pct == pytest.approx(50.0)
    assert {row.symbol for row in detail.positions} == {"OK"}


def test_limit_down_defers_then_fills_next_session(tmp_path: Path) -> None:
    d0, d1, d2, d3 = weekdays(D0, 4)
    symbol = "600000"
    bars = frame(
        [
            flat(symbol, d0, 10.0, asset="STOCK"),
            flat(symbol, d1, 10.0, asset="STOCK"),
            bar(
                symbol,
                d2,
                open_=9.0,
                high=9.0,
                low=8.9,
                close=9.0,
                pre_close=10.0,
                asset="STOCK",
                up=11.0,
                down=9.0,
                volume=5e7,
            ),
            bar(
                symbol,
                d3,
                open_=9.5,
                high=9.8,
                low=9.2,
                close=9.6,
                pre_close=9.0,
                asset="STOCK",
                up=9.9,
                down=8.1,
            ),
        ]
    )
    spec = make_spec("ld", start=d1, asset_class="CN_STOCK")
    strategy = ScriptedStrategy({d0: [target(symbol, 0.4, "STOCK", score=3.0)], d1: []}, rebalance_on={d1})
    ledger = run_engine(tmp_path / "ld.db", [(spec, strategy)], {"u": bars}, start=d1, end=d3)
    detail = ledger.get_strategy_detail("ld")
    sells = [row for row in detail.orders if row.side == "SELL"]
    assert [row.exec_date for row in sells] == [d2, d3]
    assert sells[0].status == "DEFERRED_LIMIT_DOWN"
    assert sells[0].filled_shares == 0
    assert sells[1].status == "FILLED"
    assert sells[1].filled_shares == sells[0].target_shares > 0
    assert detail.positions == []
    nav = {row.trade_date: row for row in detail.nav_series}
    assert nav[d2].positions_count == 1
    assert nav[d2].cash == pytest.approx(nav[d1].cash)
    assert nav[d3].positions_count == 0
    assert nav[d3].cash > nav[d2].cash


def test_limit_guard_rejects_gap_up(tmp_path: Path) -> None:
    d0, d1 = weekdays(D0, 2)
    symbol = "510500"
    bars = frame(
        [
            flat(symbol, d0, 10.0, asset="ETF"),
            bar(
                symbol,
                d1,
                open_=11.0,
                high=11.2,
                low=10.8,
                close=11.0,
                pre_close=10.0,
                asset="ETF",
                up=12.0,
                down=8.0,
            ),
        ]
    )
    spec = make_spec("guard", start=d1, asset_class="CN_ETF")
    strategy = ScriptedStrategy({d0: [target(symbol, 0.4, "ETF", guard=0.025)]})
    ledger = run_engine(tmp_path / "guard.db", [(spec, strategy)], {"u": bars}, start=d1, end=d1)
    detail = ledger.get_strategy_detail("guard")
    order = detail.orders[0]
    assert order.status == "REJECTED_LIMIT_GUARD"
    assert order.filled_shares == 0
    assert order.ref_close == pytest.approx(10.0)
    assert order.limit_guard_price == pytest.approx(10.25)
    assert detail.positions == []
    assert detail.overview.buy_fill_rate_pct == pytest.approx(0.0)


def test_etf_stamp_zero_and_stock_sell_stamp(tmp_path: Path) -> None:
    d0, d1, d2 = weekdays(D0, 3)
    bars = frame(
        [
            flat("510300", day, 10.0, asset="ETF", name="ETF")
            for day in (d0, d1, d2)
        ]
        + [
            flat("600000", day, 10.0, asset="STOCK", name="Stock")
            for day in (d0, d1, d2)
        ]
    )
    spec = make_spec("fees", start=d1)
    strategy = ScriptedStrategy(
        {
            d0: [target("510300", 0.3, "ETF", score=2.0), target("600000", 0.3, "STOCK", score=1.0)],
            d1: [],
        },
        rebalance_on={d1},
    )
    ledger = run_engine(tmp_path / "fees.db", [(spec, strategy)], {"u": bars}, start=d1, end=d2)
    detail = ledger.get_strategy_detail("fees")
    orders = {(row.symbol, row.side): row for row in detail.orders}

    etf_buy, stk_buy = orders[("510300", "BUY")], orders[("600000", "BUY")]
    etf_sell, stk_sell = orders[("510300", "SELL")], orders[("600000", "SELL")]
    assert etf_buy.status == stk_buy.status == etf_sell.status == stk_sell.status == "FILLED"
    assert etf_sell.exec_date == d2 and etf_sell.exec_date > etf_buy.exec_date

    assert etf_buy.stamp_duty == 0.0
    assert stk_buy.stamp_duty == 0.0
    assert etf_sell.stamp_duty == 0.0
    assert stk_sell.stamp_duty == pytest.approx(stk_sell.notional * 0.0005)

    assert etf_buy.exec_price == pytest.approx(10.0 * 1.0005)
    assert etf_sell.exec_price == pytest.approx(10.0 * (1.0 - 0.0005))
    assert stk_buy.exec_price == pytest.approx(10.0 * 1.0008)
    assert stk_sell.exec_price == pytest.approx(10.0 * (1.0 - 0.0008))
    assert etf_buy.commission == pytest.approx(max(0.5, etf_buy.notional * 0.0001))
    assert stk_buy.commission == pytest.approx(max(5.0, stk_buy.notional * 0.0002))
    assert stk_sell.commission == pytest.approx(max(5.0, stk_sell.notional * 0.0002))
    assert etf_sell.asset_type == "ETF"
    assert stk_sell.asset_type == "STOCK"
    assert detail.positions == []


def test_ex_dividend_adj_factor_has_zero_fake_loss(tmp_path: Path) -> None:
    d0, d1, d2 = weekdays(D0, 3)
    symbol = "510300"
    bars = frame(
        [
            flat(symbol, d0, 10.0, asset="ETF", adj=1.0),
            flat(symbol, d1, 10.0, asset="ETF", adj=1.0),
            bar(
                symbol,
                d2,
                open_=8.0,
                high=8.2,
                low=7.9,
                close=8.0,
                pre_close=10.0,
                asset="ETF",
                adj=1.25,
                up=20.0,
                down=1.0,
            ),
        ]
    )
    spec = make_spec("div", start=d1, asset_class="CN_ETF")
    strategy = ScriptedStrategy({d0: [target(symbol, 0.5, "ETF")]})
    ledger = run_engine(tmp_path / "div.db", [(spec, strategy)], {"u": bars}, start=d1, end=d2)
    detail = ledger.get_strategy_detail("div")
    nav = {row.trade_date: row for row in detail.nav_series}
    pos = detail.positions[0]
    assert pos.shares == 50_000
    assert pos.close_price == pytest.approx(8.0)
    assert pos.prev_close == pytest.approx(10.0)
    assert pos.daily_pnl == pytest.approx(0.0, abs=1e-6)
    assert nav[d2].daily_pnl == pytest.approx(0.0, abs=1e-6)
    assert nav[d2].nav == pytest.approx(nav[d1].nav, abs=1e-6)
    assert nav[d2].market_value == pytest.approx(400_000.0)
    assert nav[d2].cash - nav[d1].cash == pytest.approx(100_000.0)
    assert nav[d1].market_value == pytest.approx(500_000.0)
    state = ledger.load_state("div")
    assert state["positions"][symbol]["last_adj_factor"] == pytest.approx(1.25)
    assert state["positions"][symbol]["shares"] == 50_000


def test_incremental_step_matches_full_backfill(tmp_path: Path) -> None:
    days = weekdays(D0, 5)
    d0, d1, d2, d3, d4 = days
    etf, stock = "510300", "600000"

    def path(symbol: str, asset: str, closes: list[float], adjs: list[float]) -> list[dict]:
        rows = []
        prev = closes[0]
        for day, close, adj in zip(days, closes, adjs, strict=True):
            rows.append(
                bar(
                    symbol,
                    day,
                    open_=prev,
                    high=max(prev, close) * 1.01,
                    low=min(prev, close) * 0.99,
                    close=close,
                    pre_close=prev,
                    asset=asset,
                    adj=adj,
                    up=prev * 1.2,
                    down=prev * 0.8,
                )
            )
            prev = close
        return rows

    bars = frame(
        path(etf, "ETF", [10.0, 10.2, 10.3, 10.5, 10.4], [1.0, 1.0, 1.0, 1.001, 1.001])
        + path(stock, "STOCK", [10.0, 10.1, 10.4, 10.2, 10.3], [1.0, 1.0, 1.0, 1.0, 1.0])
    )
    book = {
        d0: [target(etf, 0.3, "ETF", 2.0, guard=0.05, stop=0.5, take=0.5), target(stock, 0.3, "STOCK", 1.0, guard=0.05, stop=0.5, take=0.5)],
        d2: [target(etf, 0.1, "ETF", 2.0, guard=0.05, stop=0.5, take=0.5), target(stock, 0.4, "STOCK", 1.0, guard=0.05, stop=0.5, take=0.5)],
    }
    spec = make_spec("parity", start=d1)

    full = run_engine(
        tmp_path / "full.db",
        [(spec, ScriptedStrategy(book, rebalance_on={d2}))],
        {"u": bars},
        start=d1,
        end=d4,
    )
    split_db = tmp_path / "split.db"
    split = run_engine(
        split_db,
        [(spec, ScriptedStrategy(book, rebalance_on={d2}))],
        {"u": bars},
        start=d1,
        end=d2,
    )
    split = run_engine(
        split_db,
        [(spec, ScriptedStrategy(book, rebalance_on={d2}))],
        {"u": bars},
        start=d1,
        end=d4,
    )
    full_dump = full.get_strategy_detail("parity").model_dump(mode="json")
    split_dump = split.get_strategy_detail("parity").model_dump(mode="json")
    assert split_dump == full_dump
    assert len(full_dump["nav_series"]) == 4


def test_rankings_and_dashboard_roundtrip(tmp_path: Path) -> None:
    d0, d1, d2 = weekdays(D0, 3)

    def leg(symbol: str, asset: str, close2: float) -> list[dict]:
        return [
            flat(symbol, d0, 10.0, asset=asset),
            flat(symbol, d1, 10.0, asset=asset),
            bar(
                symbol,
                d2,
                open_=10.0,
                high=max(10.0, close2) * 1.01,
                low=min(10.0, close2) * 0.99,
                close=close2,
                pre_close=10.0,
                asset=asset,
                up=20.0,
                down=1.0,
            ),
        ]

    bars = frame(leg("UP", "ETF", 11.0) + leg("DN", "STOCK", 9.2) + leg("MID", "ETF", 9.9))
    alpha = make_spec("alpha", name="Alpha", start=d1)
    beta = make_spec("beta", name="Beta", start=d1)
    sa = ScriptedStrategy({d0: [target("UP", 0.25, "ETF", 3.0), target("DN", 0.25, "STOCK", 2.0)]})
    sb = ScriptedStrategy({d0: [target("MID", 0.4, "ETF", 1.0)]})
    ledger = run_engine(tmp_path / "rank.db", [(alpha, sa), (beta, sb)], {"u": bars}, start=d1, end=d2)
    dash = ledger.get_dashboard(snapshot_id="snap-rank")
    restored = PaperDashboardResponse.model_validate_json(dash.model_dump_json())
    assert restored.model_dump(mode="json") == dash.model_dump(mode="json")
    assert dash.disk_budget is None
    assert dash.as_of_date == d2

    losers = dash.position_daily_losers
    assert [row.symbol for row in losers] == ["DN", "MID"]
    assert losers[0].daily_pnl < losers[1].daily_pnl < 0
    assert [row.rank for row in losers] == [1, 2]
    assert dash.position_daily_gainers[0].symbol == "UP"
    assert dash.position_daily_gainers[0].daily_pnl > 0
    assert [row.symbol for row in dash.position_cum_losers] == ["DN", "MID"]
    assert dash.position_cum_gainers[0].symbol == "UP"
    assert dash.strategy_ranking_daily[0].strategy_id == "alpha"
    assert dash.strategy_ranking_cum[0].strategy_id == "alpha"
    assert dash.strategies[0].rank_by_daily_pnl == 1 or dash.strategies[1].rank_by_daily_pnl == 1
    winner = next(row for row in dash.strategies if row.spec.strategy_id == "alpha")
    assert winner.rank_by_daily_pnl == 1
    assert winner.rank_by_cum_pnl == 1


def test_cum_ranking_adds_realized_and_unrealized() -> None:
    as_of = date(2026, 2, 4)
    spec = make_spec("mix", start=as_of, name="Mix")
    overview = PaperStrategyOverview(
        spec=spec,
        as_of_date=as_of,
        nav=1_000_000.0,
        initial_capital=1_000_000.0,
        daily_pnl=0.0,
        daily_return_pct=0.0,
        cum_pnl=0.0,
        cum_return_pct=0.0,
        ann_return_pct=0.0,
        sharpe=0.0,
        max_dd_pct=0.0,
        win_rate_pct=0.0,
        realized_pnl=100.0,
        unrealized_pnl=-150.0,
        positions_count=2,
        cash_pct=50.0,
        buy_fill_rate_pct=100.0,
        total_orders=2,
        filled_orders=2,
        rejected_orders=0,
    )

    def pos(symbol: str, daily: float, unreal: float) -> PaperPositionRecord:
        return PaperPositionRecord(
            strategy_id="mix",
            as_of_date=as_of,
            symbol=symbol,
            name=symbol,
            asset_type="STOCK",
            shares=100,
            avg_cost=10.0,
            close_price=10.0,
            prev_close=10.0,
            market_value=1000.0,
            weight_pct=1.0,
            daily_pnl=daily,
            daily_return_pct=0.0,
            unrealized_pnl=unreal,
            unrealized_return_pct=0.0,
            entry_date=date(2026, 2, 3),
            holding_days=1,
        )

    rankings = build_pnl_rankings(
        overviews=[overview],
        positions=[pos("WIN", 10.0, -100.0), pos("LOSE", -20.0, -50.0)],
        symbol_realized={("mix", "WIN"): 500.0, ("mix", "LOSE"): -400.0, ("mix", "FLAT"): -10.0},
        symbol_meta={
            ("mix", "WIN"): {"name": "WIN", "asset_type": "STOCK", "realized": 500.0, "cost_basis": 1000.0},
            ("mix", "LOSE"): {"name": "LOSE", "asset_type": "STOCK", "realized": -400.0, "cost_basis": 1000.0},
            ("mix", "FLAT"): {"name": "FLAT", "asset_type": "ETF", "realized": -10.0, "cost_basis": 100.0},
        },
        as_of_date=as_of,
    )
    gainers = rankings["position_cum_gainers"]
    losers = rankings["position_cum_losers"]
    assert gainers[0].symbol == "WIN"
    assert gainers[0].cum_pnl == pytest.approx(400.0)
    assert gainers[0].realized_pnl == pytest.approx(500.0)
    assert gainers[0].unrealized_pnl == pytest.approx(-100.0)
    assert [row.symbol for row in losers] == ["LOSE", "FLAT"]
    assert losers[0].cum_pnl == pytest.approx(-450.0)
    assert losers[0].rank == 1
    assert losers[1].status_tag == "CLOSED"
    assert rankings["position_daily_losers"][0].symbol == "LOSE"
    assert rankings["strategy_ranking_daily"][0].rank == 1
    assert rankings["strategy_ranking_daily"][0].asset_type == "STRATEGY"
