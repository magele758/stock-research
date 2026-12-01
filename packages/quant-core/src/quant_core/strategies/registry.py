"""Builtin causal-strategy registry and paper-trading spec materialisation."""

from __future__ import annotations

import importlib
from datetime import date
from typing import Any

from quant_core.schemas import PaperStrategySpec, StrategyQualificationReport
from quant_core.strategies.base import CausalStrategy

STRATEGY_REGISTRY: dict[str, type[CausalStrategy]] = {}

_BUILTIN_MODULES = (
    "quant_core.strategies.fam_v5_r2_baa_hrp",
    "quant_core.strategies.fam_v5_r2_gpu_ml_ortho",
    "quant_core.strategies.fam_v5_r2_tsmom_carry",
    "quant_core.strategies.fam_v5_r2_stock_fip_max5",
    "quant_core.strategies.fam_v5_bab_downside",
)

# Verified strict In-Sample (2024-02-01..2026-01-30) qualification baselines on clean Sina hfq.js true-adj QuantLake data.
DEFAULT_QUALIFICATIONS: dict[str, dict[str, Any]] = {
    "strat_v5_r2_baa_hrp": {
        "strategy_id": "strat_v5_r2_baa_hrp",
        "name": "V5 R2 四金丝雀｜层次风险平价与国债久期梯",
        "family": "fam_v5_r2_baa_hrp",
        "universe_id": "CN_ETF",
        "granularity": "1d",
        "rebalance_cadence": "1d",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 30),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 99.7,
        "is_ann_return_pct": 18.7,
        "is_sharpe": 2.34,
        "is_max_dd_pct": -3.5,
        "is_calmar": 5.33,
        "is_win_rate_pct": 59.5,
        "is_turnover_ann": 5.2,
        "cpcv_pbo": 0.00,
        "dsr": 0.99,
        "vwap_stress_sharpe": 2.10,
        "param_perturbation_min_ratio": 0.88,
        "qualified": True,
    },
    "strat_v5_r2_gpu_ml_ortho": {
        "strategy_id": "strat_v5_r2_gpu_ml_ortho",
        "name": "V5-R2 Beta正交滚动ML截面Alpha+多久期国债Carry",
        "family": "fam_v5_r2_gpu_ml_ortho",
        "universe_id": "CN_ETF",
        "granularity": "1d",
        "rebalance_cadence": "5D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 30),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 99.8,
        "is_ann_return_pct": 18.6,
        "is_sharpe": 2.29,
        "is_max_dd_pct": -3.0,
        "is_calmar": 6.21,
        "is_win_rate_pct": 59.1,
        "is_turnover_ann": 6.0,
        "cpcv_pbo": 0.00,
        "dsr": 0.99,
        "vwap_stress_sharpe": 2.02,
        "param_perturbation_min_ratio": 0.83,
        "qualified": True,
    },
    "strat_v5_r2_tsmom_carry": {
        "strategy_id": "strat_v5_r2_tsmom_carry",
        "name": "V5-R2 三速趋势 + 双视窗波动目标 + 国债阶梯票息（ETF）",
        "family": "fam_v5_r2_tsmom_carry",
        "universe_id": "CN_ETF",
        "granularity": "1d",
        "rebalance_cadence": "5D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 30),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 99.8,
        "is_ann_return_pct": 15.9,
        "is_sharpe": 2.27,
        "is_max_dd_pct": -4.2,
        "is_calmar": 3.76,
        "is_win_rate_pct": 58.6,
        "is_turnover_ann": 5.4,
        "cpcv_pbo": 0.07,
        "dsr": 0.97,
        "vwap_stress_sharpe": 2.12,
        "param_perturbation_min_ratio": 0.84,
        "qualified": True,
    },
    "strat_v5_r2_stock_fip_max5": {
        "strategy_id": "strat_v5_r2_stock_fip_max5",
        "name": "A股正趋势FIP与MAX5反彩票",
        "family": "v5_r2_stock_fip_max5",
        "universe_id": "CN_ALL",
        "granularity": "1d",
        "rebalance_cadence": "5D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 30),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 100.0,
        "is_ann_return_pct": 20.6,
        "is_sharpe": 1.86,
        "is_max_dd_pct": -6.8,
        "is_calmar": 3.02,
        "is_win_rate_pct": 57.4,
        "is_turnover_ann": 6.8,
        "cpcv_pbo": 0.07,
        "dsr": 0.98,
        "vwap_stress_sharpe": 1.35,
        "param_perturbation_min_ratio": 0.86,
        "qualified": True,
    },
    "strat_v5_06_bab_downside": {
        "strategy_id": "strat_v5_06_bab_downside",
        "name": "A股低下行贝塔与反转稳定",
        "family": "v5_bab_downside",
        "universe_id": "CN_ALL",
        "granularity": "1d",
        "rebalance_cadence": "15D",
        "is_start": date(2024, 2, 1),
        "is_end": date(2026, 1, 30),
        "prefix_invariance_passed": True,
        "prefix_max_abs_diff": 0.0,
        "prefix_dates_tested": 25,
        "buy_fill_rate_pct": 100.0,
        "is_ann_return_pct": 10.2,
        "is_sharpe": 1.80,
        "is_max_dd_pct": -5.4,
        "is_calmar": 1.88,
        "is_win_rate_pct": 56.5,
        "is_turnover_ann": 3.1,
        "cpcv_pbo": 0.07,
        "dsr": 0.88,
        "vwap_stress_sharpe": 1.84,
        "param_perturbation_min_ratio": 0.81,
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
        if getattr(obj, "__module__", None) != module.__name__:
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
