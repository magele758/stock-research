"""Tonghuashun importer, FIFO / concentration diagnosis, and MiniQMT bridge guard."""

from __future__ import annotations

import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from quant_core.paper.broker_import import (
    BrokerPortfolioStore,
    normalize_cn_symbol,
    parse_tonghuashun_holdings,
    parse_tonghuashun_trades,
)
from quant_core.paper.ledger import PaperLedger
from quant_core.schemas import (
    BrokerHoldingInput,
    BrokerImportRequest,
    BrokerTradeInput,
    PaperDailyNavRecord,
    PaperDailySignalItem,
    PaperStrategySpec,
)

ROOT = Path(__file__).resolve().parents[3]
BRIDGE = ROOT / "scripts" / "miniqmt_readonly_bridge.py"
D0 = date(2026, 2, 2)


def test_normalize_cn_symbol_formats() -> None:
    assert normalize_cn_symbol('="510300"') == "510300.SH"
    assert normalize_cn_symbol('="600519"') == "600519.SH"
    assert normalize_cn_symbol("159915") == "159915.SZ"
    assert normalize_cn_symbol("000001") == "000001.SZ"
    assert normalize_cn_symbol("300750") == "300750.SZ"
    assert normalize_cn_symbol("688981") == "688981.SH"
    assert normalize_cn_symbol("588000") == "588000.SH"
    assert normalize_cn_symbol("830799") == "830799.BJ"
    assert normalize_cn_symbol("430047") == "430047.BJ"
    assert normalize_cn_symbol("920001") == "920001.BJ"
    assert normalize_cn_symbol("SH600519") == "600519.SH"
    assert normalize_cn_symbol("sz000001") == "000001.SZ"
    assert normalize_cn_symbol("600519.SH") == "600519.SH"


def test_parse_tonghuashun_holdings_tsv_csv_and_summary() -> None:
    tsv = """证券代码\t证券名称\t股票余额\t可用余额\t成本价\t市价\t市值\t浮动盈亏
="600519"\t贵州茅台\t100\t80\t1,500.00\t¥1,600.00\t160,000\t10,000
000001\t平安银行\t0\t0\t10\t11\t0\t0
合计\t\t100\t\t\t\t160,000\t10,000
"""
    rows = parse_tonghuashun_holdings(tsv)
    assert len(rows) == 1
    assert rows[0].symbol == "600519.SH"
    assert rows[0].name == "贵州茅台"
    assert rows[0].shares == 100
    assert rows[0].available_shares == 80
    assert rows[0].avg_cost == pytest.approx(1500)
    assert rows[0].market_price == pytest.approx(1600)

    csv_text = """代码,名称,持仓数量,买入均价,最新价
510300,沪深300ETF,"1,200",¥3.50,3.60
159915,创业板ETF,500,2.00,2.10
"""
    csv_rows = parse_tonghuashun_holdings(csv_text)
    assert [row.symbol for row in csv_rows] == ["510300.SH", "159915.SZ"]
    assert csv_rows[0].shares == 1200
    assert csv_rows[0].avg_cost == pytest.approx(3.5)
    assert csv_rows[0].market_price == pytest.approx(3.6)

    pasted = """证券代码  证券名称  当前持仓  参考成本价  现价
300750  宁德时代  200  180.5  190
"""
    pasted_rows = parse_tonghuashun_holdings(pasted)
    assert pasted_rows[0].symbol == "300750.SZ"
    assert pasted_rows[0].shares == 200


def test_parse_trades_dates_sides_and_fees() -> None:
    text = """成交日期,证券代码,证券名称,业务名称,成交数量,成交均价,成交金额,手续费,印花税,过户费
20240102,600519,贵州茅台,证券买入,100,10,1000,1.5,2,0.5
2024-01-03,SH600519,贵州茅台,证券卖出,50,15,750,1,1,0
2024/01/04,159915,创业板,申购,200,2,400,0.2,0,0
20240105,000001,平安银行,赎回,10,8,80,0,0,0
"""
    rows = parse_tonghuashun_trades(text)
    assert [row.side for row in rows] == ["BUY", "SELL", "BUY", "SELL"]
    assert rows[0].trade_date == date(2024, 1, 2)
    assert rows[1].trade_date == date(2024, 1, 3)
    assert rows[2].trade_date == date(2024, 1, 4)
    assert rows[0].symbol == "600519.SH"
    assert rows[0].fee == pytest.approx(4.0)
    assert rows[1].symbol == "600519.SH"
    assert rows[2].symbol == "159915.SZ"
    assert rows[3].symbol == "000001.SZ"


def test_import_weighted_cost_and_fifo_realized(tmp_path: Path) -> None:
    store = BrokerPortfolioStore(tmp_path / "broker.db")
    req = BrokerImportRequest(
        account_label="ths",
        broker="tonghuashun",
        cash_cny=0,
        holdings=[
            BrokerHoldingInput(symbol="600519", name="茅台", shares=100, avg_cost=10),
            BrokerHoldingInput(symbol="600519.SH", name="贵州茅台", shares=300, avg_cost=20),
        ],
        trades=[
            BrokerTradeInput(trade_date=date(2024, 1, 2), symbol="600519", side="BUY", shares=100, price=10, fee=0),
            BrokerTradeInput(trade_date=date(2024, 1, 3), symbol="600519.SH", side="BUY", shares=100, price=12, fee=0),
            BrokerTradeInput(trade_date=date(2024, 1, 4), symbol="SH600519", side="SELL", shares=150, price=15, fee=0),
        ],
    )
    result = store.import_payload(req)
    assert result["holdings"] == 1
    assert result["trades"] == 3
    accounts = store.list_accounts()
    assert accounts[0]["account_label"] == "ths"
    assert accounts[0]["holdings_count"] == 1
    bars = pl.DataFrame({"symbol": ["600519.SH"], "trade_date": [date(2024, 1, 5)], "close": [15.0], "pre_close": [15.0]})
    evaluated = store.evaluate("ths", bars, None, "snap-fifo")
    assert evaluated.holdings[0].shares == 400
    assert evaluated.holdings[0].avg_cost == pytest.approx(17.5)
    assert evaluated.realized_pnl_from_trades == pytest.approx(650.0)
    assert evaluated.snapshot_id == "snap-fifo"


def test_hhi_concentration_and_price_fallback(tmp_path: Path) -> None:
    store = BrokerPortfolioStore(tmp_path / "broker.db")
    store.import_payload(
        BrokerImportRequest(
            account_label="conc",
            cash_cny=0,
            holdings=[
                BrokerHoldingInput(symbol="600519", name="茅台", shares=50, avg_cost=10, market_price=10),
                BrokerHoldingInput(symbol="000001", name="平安", shares=50, avg_cost=10, market_price=10),
            ],
        )
    )
    evaluated = store.evaluate("conc", pl.DataFrame(), None, "snap-hhi")
    assert evaluated.concentration_hhi == pytest.approx(0.5)
    assert evaluated.top3_weight_pct == pytest.approx(100.0)
    assert evaluated.holdings[0].latest_price == pytest.approx(10.0)
    assert any("单票集中度超 25%" in flag for flag in evaluated.risk_flags)
    assert any("HHI" in flag for flag in evaluated.risk_flags)
    assert {row.action_advice for row in evaluated.holdings} == {"EXIT"}


def _spec(strategy_id: str, name: str) -> PaperStrategySpec:
    return PaperStrategySpec(
        strategy_id=strategy_id,
        name=name,
        family="test",
        description="diag",
        universe_id="u",
        asset_class="CN_MULTI",
        rebalance_cadence="weekly",
        active=True,
    )


def _nav(strategy_id: str) -> PaperDailyNavRecord:
    return PaperDailyNavRecord(
        strategy_id=strategy_id,
        trade_date=D0,
        nav=1_000_000,
        cash=1_000_000,
        market_value=0,
        daily_pnl=0,
        daily_return_pct=0,
        cum_pnl=0,
        cum_return_pct=0,
        drawdown_pct=0,
        positions_count=0,
    )


def _signal(strategy_id: str, name: str, symbol: str, weight: float, asset: str = "STOCK") -> PaperDailySignalItem:
    return PaperDailySignalItem(
        strategy_id=strategy_id,
        strategy_name=name,
        signal_date=D0,
        expected_exec_date=D0,
        symbol=symbol,
        name=name + symbol,
        asset_type=asset,  # type: ignore[arg-type]
        action="BUY",
        target_weight_pct=weight,
        ref_close=10,
    )


def _seed_ledger(path: Path) -> PaperLedger:
    ledger = PaperLedger(path)
    ledger.upsert_strategy(_spec("s1", "策略甲"))
    ledger.upsert_strategy(_spec("s2", "策略乙"))
    ledger.save_day_snapshot(
        nav=_nav("s1"),
        positions=[],
        orders=[],
        signals=[
            _signal("s1", "策略甲", "600519.SH", 30),
            _signal("s1", "策略甲", "510300.SH", 20, "ETF"),
            _signal("s1", "策略甲", "159915.SZ", 40, "ETF"),
        ],
        state={"last_trade_date": D0.isoformat()},
    )
    ledger.save_day_snapshot(
        nav=_nav("s2"),
        positions=[],
        orders=[],
        signals=[
            _signal("s2", "策略乙", "600519.SH", 30),
            _signal("s2", "策略乙", "510300.SH", 20, "ETF"),
        ],
        state={"last_trade_date": D0.isoformat()},
    )
    return ledger


def test_strategy_overlap_exit_trim_add_and_buy_new(tmp_path: Path) -> None:
    store = BrokerPortfolioStore(tmp_path / "broker.db")
    ledger = _seed_ledger(tmp_path / "paper.db")
    store.import_payload(
        BrokerImportRequest(
            account_label="mix",
            cash_cny=10_000,
            holdings=[
                BrokerHoldingInput(symbol="600519", name="茅台", shares=50, avg_cost=10, market_price=10),
                BrokerHoldingInput(symbol="000001", name="平安", shares=50, avg_cost=10, market_price=8),
            ],
        )
    )
    evaluated = store.evaluate("mix", pl.DataFrame(), ledger, "snap-mix")
    by_symbol = {row.symbol: row for row in evaluated.holdings}
    assert by_symbol["600519.SH"].action_advice == "ADD"
    assert by_symbol["600519.SH"].strategy_votes == 2
    assert by_symbol["600519.SH"].consensus_target_weight_pct == pytest.approx(30)
    assert by_symbol["600519.SH"].weight_gap_pct < -3
    assert "策略甲" in by_symbol["600519.SH"].supporting_strategies
    assert by_symbol["000001.SZ"].action_advice == "EXIT"
    assert by_symbol["000001.SZ"].unrealized_return_pct == pytest.approx(-20)
    assert evaluated.strategy_overlap_pct < 30
    assert any("重合度偏低" in flag for flag in evaluated.risk_flags)
    assert any("浮亏超 10%" in flag for flag in evaluated.risk_flags)
    suggestions = {row.symbol: row.action_advice for row in evaluated.rebalance_suggestions}
    assert suggestions["600519.SH"] == "ADD"
    assert suggestions["000001.SZ"] == "EXIT"
    assert suggestions["510300.SH"] == "BUY_NEW"
    buy_new = next(row for row in evaluated.rebalance_suggestions if row.symbol == "510300.SH")
    assert buy_new.strategy_votes == 2
    assert buy_new.consensus_target_weight_pct == pytest.approx(20)
    lone = next(row for row in evaluated.rebalance_suggestions if row.symbol == "159915.SZ")
    assert lone.strategy_votes == 1
    assert lone.consensus_target_weight_pct == pytest.approx(20)

    trim_store = BrokerPortfolioStore(tmp_path / "trim.db")
    trim_ledger = PaperLedger(tmp_path / "trim_paper.db")
    trim_ledger.upsert_strategy(_spec("only", "单策略"))
    trim_ledger.save_day_snapshot(
        nav=_nav("only"),
        positions=[],
        orders=[],
        signals=[_signal("only", "单策略", "600519.SH", 30)],
        state={"last_trade_date": D0.isoformat()},
    )
    trim_store.import_payload(
        BrokerImportRequest(
            account_label="trim",
            cash_cny=7_000,
            holdings=[BrokerHoldingInput(symbol="600519", name="茅台", shares=300, avg_cost=10, market_price=10)],
        )
    )
    trimmed = trim_store.evaluate("trim", pl.DataFrame(), trim_ledger, "snap-trim")
    assert trimmed.holdings[0].weight_pct == pytest.approx(30)
    assert trimmed.holdings[0].action_advice == "TRIM"
    assert any("单票集中度超 25%" in flag for flag in trimmed.risk_flags)


def test_momentum_exit_daily_pnl_and_high_vol(tmp_path: Path) -> None:
    store = BrokerPortfolioStore(tmp_path / "broker.db")
    days = [D0 + timedelta(days=offset) for offset in range(21)]
    closes = [100 - offset * 0.5 for offset in range(21)]
    store.import_payload(
        BrokerImportRequest(
            account_label="mom",
            cash_cny=100_000,
            holdings=[BrokerHoldingInput(symbol="600519", name="茅台", shares=10, avg_cost=closes[-1])],
        )
    )
    bars = pl.DataFrame(
        {
            "symbol": ["600519.SH"] * 21,
            "trade_date": days,
            "close": closes,
            "asset_type": ["STOCK"] * 21,
        }
    )
    evaluated = store.evaluate("mom", bars, None, "snap-mom")
    holding = evaluated.holdings[0]
    assert holding.mom_20d_pct is not None and holding.mom_20d_pct < -8
    assert holding.unrealized_return_pct == pytest.approx(0)
    assert holding.action_advice == "EXIT"
    assert holding.latest_date == days[-1]
    assert holding.daily_pnl == pytest.approx(10 * (closes[-1] - closes[-2]))
    assert evaluated.as_of_date == days[-1]
    assert holding.vol_20d_ann_pct is not None

    wild_days = [D0 + timedelta(days=offset) for offset in range(12)]
    wild_close = [100.0 if offset % 2 == 0 else 130.0 for offset in range(12)]
    store.import_payload(
        BrokerImportRequest(
            account_label="vol",
            cash_cny=0,
            holdings=[BrokerHoldingInput(symbol="000001", name="平安", shares=10, avg_cost=100)],
        )
    )
    wild = pl.DataFrame({"symbol": ["000001.SZ"] * 12, "trade_date": wild_days, "close": wild_close})
    volatile = store.evaluate("vol", wild, None, "snap-vol")
    assert volatile.portfolio_vol_20d_ann_pct is not None
    assert volatile.portfolio_vol_20d_ann_pct > 40
    assert any("组合年化波动率偏高" in flag for flag in volatile.risk_flags)


def test_miniqmt_bridge_help_and_syntax() -> None:
    assert BRIDGE.is_file()
    source = BRIDGE.read_text(encoding="utf-8")
    assert "order_stock(" not in source
    assert "query_stock_positions" in source
    assert "query_stock_trades" in source
    assert "query_stock_asset" in source
    help_run = subprocess.run([sys.executable, str(BRIDGE), "--help"], check=False, capture_output=True, text=True)
    assert help_run.returncode == 0
    assert "read-only" in help_run.stdout.lower() or "只读" in help_run.stdout
    assert "--dry-run" in help_run.stdout
    assert "--sample-ths-csv" in help_run.stdout
    compile_run = subprocess.run([sys.executable, "-m", "py_compile", str(BRIDGE)], check=False, capture_output=True, text=True)
    assert compile_run.returncode == 0, compile_run.stderr
    refused = subprocess.run([sys.executable, str(BRIDGE), "--buy"], check=False, capture_output=True, text=True)
    assert refused.returncode != 0


def test_fee_adjusted_fifo(tmp_path: Path) -> None:
    store = BrokerPortfolioStore(tmp_path / "fee.db")
    store.import_payload(
        BrokerImportRequest(
            account_label="fee",
            cash_cny=0,
            holdings=[BrokerHoldingInput(symbol="510300", name="300", shares=50, avg_cost=12, market_price=12)],
            trades=[
                BrokerTradeInput(trade_date=date(2024, 1, 2), symbol="510300", side="BUY", shares=100, price=10, fee=5),
                BrokerTradeInput(trade_date=date(2024, 1, 3), symbol="510300.SH", side="BUY", shares=100, price=12, fee=5),
                BrokerTradeInput(trade_date=date(2024, 1, 4), symbol="510300", side="SELL", shares=150, price=15, fee=9),
            ],
        )
    )
    evaluated = store.evaluate("fee", pl.DataFrame(), None, "snap-fee")
    assert evaluated.realized_pnl_from_trades == pytest.approx(633.5)
    assert evaluated.holdings[0].asset_type == "ETF"
