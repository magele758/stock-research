"""Anti-lookahead audit harness: leaky vs causal strategies, fills, CPCV, qualification."""

from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from quant_core.strategies import audit as strategy_audit
from quant_core.strategies.audit import (
    check_portfolio_diversity,
    compute_cpcv_and_dsr,
    qualify_strategy,
    simulate_is_backtest,
    static_lookahead_scan,
    verify_prefix_invariance,
)
from quant_core.strategies.base import CausalStrategy, TargetAllocation
from quant_core.strategies.registry import (
    STRATEGY_REGISTRY,
    discover_builtin_strategies,
    get_paper_strategy_specs,
    register_strategy,
)

_REPO = Path(__file__).resolve().parents[3]


def _business_days(start: date, n: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < n:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _panel(rows: list[dict]) -> pl.DataFrame:
    frame = pl.DataFrame(rows)
    return frame.with_columns(pl.col("trade_date").cast(pl.Date))


class _StrategyBase(CausalStrategy):
    strategy_id = "base"
    name = "base"
    family = "test"
    description = "test strategy"
    universe_id = "TEST"
    asset_class = "CN_ETF"
    rebalance_cadence = "1D"
    indicator_summary = "close"
    execution_rules = "T+1 open"
    math_derivation = "w = f(history)"

    def generate_targets(self, bars, as_of_date, current_weights=None):
        return []


class LeakyShiftStrategy(_StrategyBase):
    """Uses an explicit negative shift and reads rows after as_of_date."""

    strategy_id = "leaky_shift"
    name = "leaky"
    family = "leaky"
    description = "lookahead probe"
    indicator_summary = "lead close"
    math_derivation = "w = 1{close.shift(-1) > 0}"

    def generate_targets(self, bars, as_of_date, current_weights=None):
        ordered = bars.sort(["trade_date", "symbol"])
        leaked = ordered.with_columns(pl.col("close").shift(-1).over("symbol").alias("_lead"))
        future = leaked.filter(pl.col("trade_date") > as_of_date)
        if future.height == 0:
            score = 0.0
            weight = 0.0
        else:
            score = float(future["close"][0])
            weight = 1.0 if score > 0 else 0.0
        symbol = str(ordered["symbol"][0]) if ordered.height else "AAA"
        return [
            TargetAllocation(
                symbol=symbol,
                target_weight=weight,
                asset_type="ETF",
                score=score,
                limit_guard_pct=0.05,
            )
        ]


class CleanMomentumStrategy(_StrategyBase):
    strategy_id = "clean_momentum"
    name = "clean"
    family = "clean"
    description = "causal momentum"
    indicator_summary = "trailing close ratio"
    math_derivation = "score = close_t / close_t-n - 1"

    @classmethod
    def default_params(cls):
        return {"lookback": 5}

    def generate_targets(self, bars, as_of_date, current_weights=None):
        hist = bars.filter(pl.col("trade_date") <= as_of_date).sort(["symbol", "trade_date"])
        if hist.is_empty():
            return []
        lookback = max(int(self.params.get("lookback", 5)), 1)
        targets: list[TargetAllocation] = []
        for symbol in hist["symbol"].unique().to_list():
            closes = hist.filter(pl.col("symbol") == symbol)["close"].to_list()
            if len(closes) < lookback:
                continue
            score = float(closes[-1]) / float(closes[-lookback]) - 1.0
            targets.append(
                TargetAllocation(
                    symbol=str(symbol),
                    target_weight=0.0,
                    asset_type="ETF",
                    score=score,
                    limit_guard_pct=0.05,
                    indicators={"mom": score},
                )
            )
        if not targets:
            return []
        winner = max(targets, key=lambda item: item.score)
        return [
            TargetAllocation(
                symbol=item.symbol,
                target_weight=1.0 if item.symbol == winner.symbol and item.score > 0 else 0.0,
                asset_type="ETF",
                score=item.score,
                limit_guard_pct=0.05,
                indicators=dict(item.indicators),
            )
            for item in targets
            if item.symbol == winner.symbol
        ]


class ScheduledWeightStrategy(_StrategyBase):
    """Deterministic weight path for fill, T+1, stamp, and limit tests."""

    strategy_id = "scheduled"
    name = "scheduled"
    family = "test"
    description = "scripted weights"
    rebalance_cadence = "1D"

    @classmethod
    def default_params(cls):
        return {
            "symbol": "510300.SH",
            "asset_type": "ETF",
            "flat_after": 99,
            "rebalance_every_n_days": 1,
            "limit_guard_pct": 0.20,
            "stop_loss_pct": None,
            "target_weight": 1.0,
        }

    def generate_targets(self, bars, as_of_date, current_weights=None):
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        seen = hist["trade_date"].n_unique() if hist.height else 0
        weight = 0.0 if seen >= int(self.params["flat_after"]) else float(self.params["target_weight"])
        stop = self.params.get("stop_loss_pct")
        return [
            TargetAllocation(
                symbol=str(self.params["symbol"]),
                target_weight=weight,
                asset_type=self.params["asset_type"],
                score=float(seen),
                limit_guard_pct=float(self.params["limit_guard_pct"]),
                stop_loss_pct=None if stop in (None, "None") else float(stop),
            )
        ]


class AlwaysLongStrategy(_StrategyBase):
    strategy_id = "always_long"
    name = "Always Long"
    family = "test"
    description = "fully invested causal hold"
    universe_id = "TEST"
    rebalance_cadence = "1D"
    indicator_summary = "hold the liquid ETF"
    execution_rules = "buy once at the next open"
    math_derivation = "w = 0.95"

    @classmethod
    def default_params(cls):
        return {"lookback": 5}

    def should_rebalance(self, trading_dates, idx):
        return idx == 0

    def generate_targets(self, bars, as_of_date, current_weights=None):
        hist = bars.filter(pl.col("trade_date") <= as_of_date).sort("trade_date")
        if hist.is_empty():
            return []
        lookback = max(int(self.params.get("lookback", 5)), 1)
        closes = hist["close"].tail(lookback).to_list()
        score = float(closes[-1]) / float(closes[0]) - 1.0 if closes else 0.0
        return [
            TargetAllocation(
                symbol=str(hist["symbol"][-1]),
                target_weight=0.95,
                asset_type="ETF",
                score=score,
                limit_guard_pct=0.08,
                indicators={"mom": score},
            )
        ]


def _trend_rows(n: int = 80, *, symbol: str = "510300.SH", vwap_mult: float = 1.0001) -> list[dict]:
    rows = []
    price = 10.0
    for day in _business_days(date(2024, 2, 1), n):
        prev = price
        price = prev * 1.0015
        rows.append(
            {
                "symbol": symbol,
                "trade_date": day,
                "open": prev,
                "high": max(prev, price),
                "low": min(prev, price),
                "close": price,
                "vwap": prev * vwap_mult,
                "volume": 50_000_000.0,
                "pre_close": prev,
                "adj_factor": 1.0,
                "is_suspended": False,
                "up_limit": prev * 1.10,
                "down_limit": prev * 0.90,
            }
        )
    return rows


def test_static_scan_flags_shift_bfill_backward_and_lead():
    source = "\n".join(
        [
            "def f(df, k):",
            "    df.shift(-1)",
            "    df.shift(-k)",
            "    df.bfill()",
            "    df.backward_fill()",
            "    df.fill_null(strategy='backward')",
            "    df.lead(1)",
            "    df.shift(1)",
        ]
    )
    findings = static_lookahead_scan(source)
    blob = " ".join(findings)
    assert ".shift(-k)" in blob
    assert ".bfill()" in blob
    assert ".backward_fill()" in blob
    assert "strategy='backward'" in blob
    assert ".lead(" in blob
    assert sum("shift(1)" in item for item in findings) == 0


def test_leaky_strategy_fails_static_scan_and_prefix_invariance():
    findings = static_lookahead_scan(LeakyShiftStrategy)
    assert findings
    assert any("shift" in item for item in findings)

    rows = []
    price = 10.0
    for day in _business_days(date(2024, 2, 1), 30):
        price += 0.1
        rows.append(
            {
                "symbol": "AAA",
                "trade_date": day,
                "open": price,
                "high": price + 0.2,
                "low": price - 0.2,
                "close": price,
                "volume": 1_000_000.0,
            }
        )
    passed, max_diff, tested, reasons = verify_prefix_invariance(
        LeakyShiftStrategy(),
        _panel(rows),
        date(2024, 2, 1),
        rows[-1]["trade_date"],
        n_dates=8,
    )
    assert tested > 0
    assert passed is False
    assert max_diff > 0.0
    assert reasons


def test_clean_strategy_prefix_invariance_is_exact():
    rows = []
    for symbol, drift in (("AAA", 0.05), ("BBB", -0.02)):
        price = 20.0
        for day in _business_days(date(2024, 2, 1), 40):
            price += drift
            rows.append(
                {
                    "symbol": symbol,
                    "trade_date": day,
                    "open": price,
                    "high": price + 0.1,
                    "low": price - 0.1,
                    "close": price,
                    "volume": 2_000_000.0,
                }
            )
    strategy = CleanMomentumStrategy()
    findings = static_lookahead_scan(CleanMomentumStrategy)
    assert findings == []
    passed, max_diff, tested, reasons = verify_prefix_invariance(
        strategy,
        _panel(rows),
        date(2024, 3, 1),
        date(2024, 3, 29),
        n_dates=6,
    )
    assert reasons == []
    assert tested >= 1
    assert passed is True
    assert max_diff == 0.0


def _flat_rows(closes: list[float], *, up_limits: list[float] | None = None, vwaps: list[float] | None = None, adj: list[float] | None = None) -> pl.DataFrame:
    days = _business_days(date(2024, 6, 3), len(closes))
    rows = []
    for i, (day, close) in enumerate(zip(days, closes, strict=True)):
        prev = closes[i - 1] if i else close
        rows.append(
            {
                "symbol": "510300.SH",
                "trade_date": day,
                "open": close if vwaps is None else (vwaps[i] if False else close),
                "high": max(prev, close) + 0.01,
                "low": min(prev, close) - 0.01,
                "close": close,
                "vwap": close if vwaps is None else vwaps[i],
                "volume_shares": 80_000_000,
                "pre_close": prev,
                "adj_factor": 1.0 if adj is None else adj[i],
                "is_suspended": False,
                "up_limit": (prev * 1.10) if up_limits is None else up_limits[i],
                "down_limit": prev * 0.90,
            }
        )
    # open is the session's tradeable print. Override explicitly below when callers pass opens via `close`
    # only for flat paths; dedicated cases rewrite open.
    return _panel(rows)


def test_simulate_open_vs_vwap_limit_up_tplus_and_etf_stamp():
    days = _business_days(date(2024, 6, 3), 4)

    def path(opens, closes, vwaps, up_limits, adj=None, down_limits=None):
        rows = []
        for i, day in enumerate(days):
            prev = closes[i - 1] if i else opens[i]
            rows.append(
                {
                    "symbol": "510300.SH",
                    "trade_date": day,
                    "open": opens[i],
                    "high": max(opens[i], closes[i]),
                    "low": min(opens[i], closes[i]),
                    "close": closes[i],
                    "vwap": vwaps[i],
                    "volume": 80_000_000.0,
                    "pre_close": prev,
                    "adj_factor": 1.0 if adj is None else adj[i],
                    "is_suspended": False,
                    "up_limit": up_limits[i],
                    "down_limit": prev * 0.5 if down_limits is None else down_limits[i],
                }
            )
        return _panel(rows)

    hold = ScheduledWeightStrategy({"flat_after": 99, "asset_type": "ETF", "rebalance_every_n_days": 1, "limit_guard_pct": 0.5, "target_weight": 0.95})
    # D1 signal, D2 fill. Open fill stays near the close; VWAP fill is far richer then marked down.
    opens = [10.0, 10.0, 10.0, 10.0]
    closes = [10.0, 10.0, 10.0, 10.0]
    panel = path(opens, closes, [10.0, 12.0, 10.0, 10.0], [20.0, 20.0, 20.0, 20.0])
    start, end = days[0], days[-1]
    open_bt = simulate_is_backtest(hold, panel, start, end, price_mode="open")
    vwap_bt = simulate_is_backtest(hold, panel, start, end, price_mode="vwap")
    assert open_bt["filled_buys"] >= 1
    assert vwap_bt["filled_buys"] >= 1
    assert vwap_bt["nav_series"][-1] < open_bt["nav_series"][-1] - 1_000

    # T+1: buy D2 open at 10, D2 close signal goes flat, but the position is still held at the D2 close of 12.
    tplus = ScheduledWeightStrategy({"flat_after": 2, "asset_type": "ETF", "limit_guard_pct": 0.5, "target_weight": 0.95})
    tplus_panel = path([10.0, 10.0, 12.0, 12.0], [10.0, 12.0, 12.0, 12.0], [10.0, 10.0, 12.0, 12.0], [30.0] * 4)
    tplus_bt = simulate_is_backtest(tplus, tplus_panel, start, end, price_mode="open")
    assert tplus_bt["nav_series"][1] > 1_000_000 * 1.10
    assert tplus_bt["filled_buys"] == 1

    # Limit-up open cannot be bought.
    blocked = ScheduledWeightStrategy(
        {"flat_after": 99, "limit_guard_pct": 0.5, "target_weight": 0.95, "rebalance_every_n_days": 100}
    )
    limit_panel = path([10.0, 11.0, 11.0, 11.0], [10.0, 11.0, 11.0, 11.0], [10.0, 11.0, 11.0, 11.0], [11.0, 11.0, 12.0, 12.0])
    limit_bt = simulate_is_backtest(blocked, limit_panel, start, end, price_mode="open")
    assert limit_bt["unbuyable_limit_up_count"] >= 1
    assert limit_bt["filled_buys"] == 0
    assert limit_bt["nav_series"][-1] == pytest.approx(1_000_000.0)

    # Same round trip: stock sell stamp makes the terminal NAV strictly worse than the ETF.
    trip = {"flat_after": 3, "limit_guard_pct": 0.5, "target_weight": 0.95, "rebalance_every_n_days": 1}
    flat = path([10.0, 10.0, 10.0, 10.0], [10.0, 10.0, 10.0, 10.0], [10.0] * 4, [20.0] * 4)
    etf = simulate_is_backtest(ScheduledWeightStrategy({**trip, "asset_type": "ETF"}), flat, start, end, price_mode="open")
    stock = simulate_is_backtest(ScheduledWeightStrategy({**trip, "asset_type": "STOCK"}), flat, start, end, price_mode="open")
    assert etf["filled_buys"] >= 1 and stock["filled_buys"] >= 1
    assert etf["nav_series"][-1] > stock["nav_series"][-1] + 50


def test_dividend_adj_factor_keeps_nav_continuous_and_limit_down_defers_sell():
    days = _business_days(date(2024, 6, 3), 3)
    rows = []
    specs = [
        (10.0, 10.0, 1.0, 11.0, 9.0),
        (10.0, 10.0, 1.0, 11.0, 9.0),
        (9.5, 9.5, 10.0 / 9.5, 11.0, 8.0),
    ]
    for day, (open_px, close_px, adj, up, down) in zip(days, specs, strict=True):
        rows.append(
            {
                "symbol": "510300.SH",
                "trade_date": day,
                "open": open_px,
                "high": max(open_px, close_px),
                "low": min(open_px, close_px),
                "close": close_px,
                "vwap": open_px,
                "volume": 50_000_000.0,
                "pre_close": close_px,
                "adj_factor": adj,
                "is_suspended": False,
                "up_limit": up,
                "down_limit": down,
            }
        )
    strategy = ScheduledWeightStrategy(
        {"flat_after": 99, "rebalance_every_n_days": 100, "limit_guard_pct": 0.5, "target_weight": 0.90, "asset_type": "ETF"}
    )
    result = simulate_is_backtest(strategy, _panel(rows), days[0], days[-1], price_mode="open")
    assert result["nav_series"][2] == pytest.approx(result["nav_series"][1], rel=0.002)

    # Buy, then the exit session opens on the limit-down and the sell is deferred.
    sell_days = _business_days(date(2024, 7, 1), 4)
    sell_rows = []
    for i, day in enumerate(sell_days):
        limit_down_day = i == 3
        sell_rows.append(
            {
                "symbol": "510300.SH",
                "trade_date": day,
                "open": 9.0 if limit_down_day else 10.0,
                "high": 9.0 if limit_down_day else 10.0,
                "low": 9.0 if limit_down_day else 10.0,
                "close": 9.0 if limit_down_day else 10.0,
                "vwap": 9.0 if limit_down_day else 10.0,
                "volume": 50_000_000.0,
                "pre_close": 10.0,
                "adj_factor": 1.0,
                "is_suspended": False,
                "up_limit": 11.0,
                "down_limit": 9.0,
            }
        )
    exiting = ScheduledWeightStrategy({"flat_after": 3, "limit_guard_pct": 0.5, "target_weight": 0.9, "asset_type": "STOCK"})
    sold = simulate_is_backtest(exiting, _panel(sell_rows), sell_days[0], sell_days[-1], price_mode="open")
    assert sold["unsellable_limit_down_count"] >= 1
    assert sold["filled_buys"] >= 1


def test_limit_guard_rejects_gapped_open():
    days = _business_days(date(2024, 8, 1), 3)
    rows = []
    for i, day in enumerate(days):
        gap = i == 1
        rows.append(
            {
                "symbol": "510300.SH",
                "trade_date": day,
                "open": 10.8 if gap else 10.0,
                "high": 10.8 if gap else 10.0,
                "low": 10.0,
                "close": 10.2 if gap else 10.0,
                "vwap": 10.5 if gap else 10.0,
                "volume": 40_000_000.0,
                "pre_close": 10.0,
                "adj_factor": 1.0,
                "is_suspended": False,
                "up_limit": 11.5,
                "down_limit": 9.0,
            }
        )
    strategy = ScheduledWeightStrategy(
        {"flat_after": 99, "limit_guard_pct": 0.025, "target_weight": 0.9, "rebalance_every_n_days": 100}
    )
    result = simulate_is_backtest(strategy, _panel(rows), days[0], days[-1], price_mode="open")
    assert result["limit_guard_rejected_count"] >= 1
    assert result["filled_buys"] == 0


def test_cpcv_pbo_dsr_and_portfolio_diversity():
    positive = [0.001] * 126
    negative = [-0.001] * 126
    pbo_pos, dsr_pos = compute_cpcv_and_dsr(positive, n_groups=6, k_test=2, embargo_days=5, n_trials=5)
    pbo_neg, dsr_neg = compute_cpcv_and_dsr(negative, n_groups=6, k_test=2, embargo_days=5, n_trials=5)
    assert pbo_pos == 0.0
    assert pbo_neg == 1.0
    assert 0.0 <= dsr_pos <= 1.0
    assert dsr_pos > dsr_neg

    rng = np.random.default_rng(7)
    noisy = rng.normal(0.0008, 0.004, size=180)
    pbo_noisy, dsr_noisy = compute_cpcv_and_dsr(noisy, n_trials=5)
    assert 0.0 <= pbo_noisy <= 1.0
    assert 0.0 <= dsr_noisy <= 1.0

    left = [0.01, -0.02, 0.03, 0.0, 0.02]
    same = list(left)
    opposite = [-0.01, 0.02, -0.03, 0.0, -0.02]
    identical = check_portfolio_diversity({"alpha": left, "clone": same})
    assert identical["max_pairwise_corr"] == pytest.approx(1.0)
    assert identical["mean_pairwise_corr"] == pytest.approx(1.0)
    assert identical["ensemble_sharpe"] > 0
    hedged = check_portfolio_diversity({"alpha": left, "beta": opposite})
    assert hedged["max_pairwise_corr"] == pytest.approx(-1.0)
    assert hedged["ensemble_ann_return_pct"] == pytest.approx(0.0, abs=1e-8)
    assert {"ensemble_sharpe", "ensemble_max_dd_pct", "ensemble_calmar"} <= set(hedged)
    solo = check_portfolio_diversity({"alpha": left})
    assert solo["max_pairwise_corr"] is None


def test_parameter_perturbation_and_qualify_strategy():
    bars = _panel(_trend_rows(90))
    start = date(2024, 2, 1)
    end = bars["trade_date"].max()
    if hasattr(end, "isoformat") and not isinstance(end, date):
        end = end
    end_date = end if isinstance(end, date) else date.fromisoformat(str(end)[:10])
    base = simulate_is_backtest(AlwaysLongStrategy({"lookback": 5}), bars, start, end_date, price_mode="open")
    min_ratio, detail = strategy_audit.test_parameter_perturbation(
        AlwaysLongStrategy,
        {"lookback": 5, "label": "keep"},
        bars,
        start,
        end_date,
        base_sharpe=base["sharpe"],
        delta=0.20,
    )
    assert "lookback:+20%" in detail
    assert "lookback:-20%" in detail
    assert "label:+20%" not in detail
    assert min_ratio == pytest.approx(1.0, abs=1e-9)

    report, qual_detail = qualify_strategy(
        AlwaysLongStrategy,
        {"lookback": 5},
        bars,
        is_start=start,
        is_end=end_date,
        n_trials=5,
        run_perturbation=True,
    )
    assert report.prefix_invariance_passed is True
    assert report.prefix_max_abs_diff == 0.0
    assert report.qualified is True, report.rejection_reasons
    assert report.is_sharpe >= 0.70
    assert report.is_max_dd_pct >= -25.0
    assert report.vwap_stress_sharpe >= 0.50
    assert report.cpcv_pbo <= 0.45
    assert report.param_perturbation_min_ratio >= 0.50
    assert report.buy_fill_rate_pct >= 92.0
    assert qual_detail["static_findings"] == []
    assert report.math_formula == "w = 0.95"

    leaky_report, _ = qualify_strategy(
        LeakyShiftStrategy,
        {},
        bars,
        is_start=start,
        is_end=end_date,
        run_perturbation=False,
    )
    assert leaky_report.qualified is False
    assert leaky_report.prefix_invariance_passed is False
    assert any("static_lookahead" in reason for reason in leaky_report.rejection_reasons)


def test_registry_discovers_safely_and_materialises_specs():
    saved = dict(STRATEGY_REGISTRY)
    STRATEGY_REGISTRY.clear()
    try:
        discovered = discover_builtin_strategies()
        assert isinstance(discovered, dict)

        @register_strategy
        class DummyAuditStrategy(_StrategyBase):
            strategy_id = "dummy_audit_spec"
            name = "Dummy Audit"
            family = "unit"
            description = "registry probe"
            universe_id = "CSI300"
            asset_class = "CN_ETF"
            rebalance_cadence = "5D"

            def generate_targets(self, bars, as_of_date, current_weights=None):
                return []

        specs = get_paper_strategy_specs()
        match = [pair for pair in specs if pair[0].strategy_id == "dummy_audit_spec"]
        assert len(match) == 1
        spec, instance = match[0]
        assert spec.universe_id == "CSI300"
        assert spec.active is True
        assert spec.start_date == date(2026, 2, 2)
        assert isinstance(instance, CausalStrategy)
    finally:
        STRATEGY_REGISTRY.clear()
        STRATEGY_REGISTRY.update(saved)


def test_cli_refuses_oos_end_without_override():
    script = _REPO / "scripts" / "audit_strategies.py"
    spec = importlib.util.spec_from_file_location("audit_strategies_cli", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    refused = module.main(["--is-end", "2026-02-01", "--lake-dir", "/tmp/quant-audit-should-not-be-created"])
    assert refused == 2
    assert module.oos_window_forbidden(date(2026, 1, 31), False) is False
    assert module.oos_window_forbidden(date(2026, 2, 1), False) is True
    assert module.oos_window_forbidden(date(2026, 2, 1), True) is False
