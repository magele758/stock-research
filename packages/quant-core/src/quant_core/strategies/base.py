"""Strict causal strategy contract for QuantLab Pro V4.0.

ANTI-LOOKAHEAD INVARIANT (ENFORCED BY `strategies/audit.py`):
- `generate_targets(bars_up_to_t, as_of_date, current_positions)` MUST ONLY inspect
  rows with `trade_date <= as_of_date`.
- Every strategy MUST pass exact prefix-invariance: outputs on `bars[trade_date <= d]`
  MUST equal outputs on full history truncated at `d` with `max_abs_diff == 0.0`.
- Targets emitted on signal date `t` are ALWAYS executed on `t+1` open (never `t` close).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

import polars as pl


@dataclass(frozen=True)
class TargetAllocation:
    """One causal target allocation emitted after day `t` close for `t+1` open execution."""

    symbol: str
    target_weight: float  # [0.0, 1.0], sum across symbols <= 1.0 (remainder is cash)
    asset_type: Literal["ETF", "STOCK"]
    score: float
    limit_guard_pct: float = 0.025  # max open gap above prev_close willing to pay (e.g. +2.5% ETF / +3.5% stock)
    stop_loss_pct: float | None = None  # optional trailing/fixed stop below entry (e.g. 0.08 = -8%)
    take_profit_pct: float | None = None
    indicators: dict[str, float] = field(default_factory=dict)
    rationale: str = ""


class CausalStrategy(ABC):
    """Base class for all audited paper-trading strategies."""

    strategy_id: str
    name: str
    family: str
    description: str
    universe_id: str
    asset_class: Literal["CN_ETF", "CN_STOCK", "CN_MULTI", "US_EQ"]
    granularity: str = "1d"
    rebalance_cadence: str = "5D"
    indicator_summary: str = ""
    execution_rules: str = ""
    math_derivation: str = ""

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params: dict[str, Any] = {**self.default_params(), **(params or {})}

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {}

    @abstractmethod
    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        """Compute strictly causal target portfolio weights using ONLY bars with `trade_date <= as_of_date`."""
        raise NotImplementedError

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        """Default rebalance cadence check (can be overridden for event-driven / daily pullback strategies)."""
        step = int(self.params.get("rebalance_every_n_days", 5))
        return idx % max(step, 1) == 0


__all__ = ["CausalStrategy", "TargetAllocation"]
