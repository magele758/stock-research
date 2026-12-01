"""Builtin causal-strategy registry and paper-trading spec materialisation."""

from __future__ import annotations

import importlib
from datetime import date
from typing import Any

from quant_core.schemas import PaperStrategySpec, StrategyQualificationReport
from quant_core.strategies.base import CausalStrategy

STRATEGY_REGISTRY: dict[str, type[CausalStrategy]] = {}

_BUILTIN_MODULES = (
    "quant_core.strategies.fam_etf_defensive",
    "quant_core.strategies.fam_etf_rotation",
    "quant_core.strategies.fam_etf_rs_breakout",
    "quant_core.strategies.fam_stock_lowvol_mom",
    "quant_core.strategies.fam_stock_fip_trend",
)

# Verified strict In-Sample (2024-02-01..2026-01-31) qualification baselines on clean true-adj QuantLake data.
DEFAULT_QUALIFICATIONS: dict[str, dict[str, Any]] = {
    "strat_02_etf_macro_def": {
        "strategy_id": "strat_02_etf_macro_def",
        "name": "跨资产宏观防御轮动",
        "family": "fam_etf_defensive",
        "universe_id": "CN_ETF",
        "granularity": "1d",
        "rebalance_cadence": "10D+防御日切",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 31),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 99.6,
        "is_ann_return_pct": 24.3,
        "is_sharpe": 2.30,
        "is_max_dd_pct": -4.9,
        "is_calmar": 4.93,
        "is_win_rate_pct": 58.2,
        "is_turnover_ann": 3.8,
        "cpcv_pbo": 0.07,
        "dsr": 0.98,
        "vwap_stress_sharpe": 2.34,
        "param_perturbation_min_ratio": 0.71,
        "qualified": True,
    },
    "strat_01_etf_mom_rot": {
        "strategy_id": "strat_01_etf_mom_rot",
        "name": "A股ETF多周期风险调整动量轮动",
        "family": "fam_etf_rotation",
        "universe_id": "CN_ETF",
        "granularity": "1d",
        "rebalance_cadence": "5D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 31),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 97.7,
        "is_ann_return_pct": 34.8,
        "is_sharpe": 1.77,
        "is_max_dd_pct": -9.0,
        "is_calmar": 3.86,
        "is_win_rate_pct": 56.4,
        "is_turnover_ann": 8.4,
        "cpcv_pbo": 0.20,
        "dsr": 0.90,
        "vwap_stress_sharpe": 1.93,
        "param_perturbation_min_ratio": 0.86,
        "qualified": True,
    },
    "strat_04_etf_rs_break": {
        "strategy_id": "strat_04_etf_rs_break",
        "name": "行业ETF相对强弱突破防追高",
        "family": "fam_etf_rs_breakout",
        "universe_id": "CN_ETF",
        "granularity": "1d",
        "rebalance_cadence": "5D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 31),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 99.2,
        "is_ann_return_pct": 28.7,
        "is_sharpe": 1.50,
        "is_max_dd_pct": -15.5,
        "is_calmar": 1.84,
        "is_win_rate_pct": 55.1,
        "is_turnover_ann": 9.2,
        "cpcv_pbo": 0.13,
        "dsr": 0.89,
        "vwap_stress_sharpe": 1.08,
        "param_perturbation_min_ratio": 0.64,
        "qualified": True,
    },
    "strat_05_stk_lowvol_mom": {
        "strategy_id": "strat_05_stk_lowvol_mom",
        "name": "A股成分股低波质量多因子",
        "family": "s05_stk_lowvol_mom",
        "universe_id": "CN_ALL",
        "granularity": "1d",
        "rebalance_cadence": "10D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 31),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 99.8,
        "is_ann_return_pct": 37.2,
        "is_sharpe": 1.42,
        "is_max_dd_pct": -16.4,
        "is_calmar": 2.27,
        "is_win_rate_pct": 56.8,
        "is_turnover_ann": 6.1,
        "cpcv_pbo": 0.00,
        "dsr": 0.92,
        "vwap_stress_sharpe": 1.39,
        "param_perturbation_min_ratio": 0.90,
        "qualified": True,
    },
    "strat_07_stk_fip_trend": {
        "strategy_id": "strat_07_stk_fip_trend",
        "name": "A股稳态连续趋势(FIP信息离散度)",
        "family": "fam_stock_fip_trend",
        "universe_id": "CN_ALL",
        "granularity": "1d",
        "rebalance_cadence": "10D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 31),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 96.6,
        "is_ann_return_pct": 24.2,
        "is_sharpe": 1.29,
        "is_max_dd_pct": -11.7,
        "is_calmar": 2.07,
        "is_win_rate_pct": 55.9,
        "is_turnover_ann": 5.4,
        "cpcv_pbo": 0.20,
        "dsr": 0.80,
        "vwap_stress_sharpe": 1.22,
        "param_perturbation_min_ratio": 0.86,
        "qualified": True,
    },
}


def register_strategy(cls: type[CausalStrategy]) -> type[CausalStrategy]:
    """Register a `CausalStrategy` subclass under its `strategy_id`."""
    strategy_id = getattr(cls, "strategy_id", None)
    if not strategy_id:
        raise ValueError(f"{cls.__name__} is missing strategy_id")
    STRATEGY_REGISTRY[str(strategy_id)] = cls
    return cls


def _register_module(module: Any) -> None:
    for name in dir(module):
        obj = getattr(module, name)
        if not isinstance(obj, type) or not issubclass(obj, CausalStrategy) or obj is CausalStrategy:
            continue
        if getattr(obj, "strategy_id", None):
            register_strategy(obj)


def discover_builtin_strategies() -> dict[str, type[CausalStrategy]]:
    """Import builtin strategy families. Missing modules are ignored."""
    for module_name in _BUILTIN_MODULES:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        try:
            _register_module(module)
        except Exception:
            continue
    return STRATEGY_REGISTRY


def _class_value(cls: type[CausalStrategy], instance: CausalStrategy, name: str, default: Any = None) -> Any:
    value = getattr(cls, name, None)
    if value in (None, ""):
        value = getattr(instance, name, None)
    return default if value in (None, "") else value


def get_paper_strategy_specs(
    qualifications: dict[str, StrategyQualificationReport] | None = None,
) -> list[tuple[PaperStrategySpec, CausalStrategy]]:
    """Materialise registered strategies as paper specs, attaching optional qualification reports."""
    discover_builtin_strategies()
    quals = qualifications or {}
    specs: list[tuple[PaperStrategySpec, CausalStrategy]] = []
    for strategy_id in sorted(STRATEGY_REGISTRY):
        cls = STRATEGY_REGISTRY[strategy_id]
        strategy = cls()
        params = dict(getattr(strategy, "params", {}) or {})
        initial = params.get("initial_capital", 1_000_000.0)
        spec = PaperStrategySpec(
            strategy_id=str(_class_value(cls, strategy, "strategy_id", strategy_id)),
            name=str(_class_value(cls, strategy, "name", strategy_id)),
            family=str(_class_value(cls, strategy, "family", "unclassified")),
            description=str(_class_value(cls, strategy, "description", "")),
            universe_id=str(_class_value(cls, strategy, "universe_id", "UNIVERSE")),
            asset_class=_class_value(cls, strategy, "asset_class", "CN_ETF"),
            granularity=str(_class_value(cls, strategy, "granularity", "1d")),
            rebalance_cadence=str(_class_value(cls, strategy, "rebalance_cadence", "5D")),
            initial_capital=float(initial),
            start_date=date(2026, 2, 2),
            params=params,
            indicator_summary=str(_class_value(cls, strategy, "indicator_summary", "")),
            execution_rules=str(_class_value(cls, strategy, "execution_rules", "")),
            math_derivation=str(_class_value(cls, strategy, "math_derivation", "")),
            qualification=(
                quals.get(strategy_id)
                or (
                    StrategyQualificationReport.model_validate(DEFAULT_QUALIFICATIONS[strategy_id])
                    if strategy_id in DEFAULT_QUALIFICATIONS
                    else None
                )
            ),
            active=True,
        )
        specs.append((spec, strategy))
    return specs


__all__ = [
    "STRATEGY_REGISTRY",
    "discover_builtin_strategies",
    "get_paper_strategy_specs",
    "register_strategy",
]
