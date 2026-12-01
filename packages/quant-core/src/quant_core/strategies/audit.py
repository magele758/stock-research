"""Anti-lookahead audit and in-sample qualification harness for causal strategies.

Signals are formed on the close of session T and filled on session T+1 (open or VWAP).
The simulator never feeds bars dated after `as_of_date` into `generate_targets`.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import math
import textwrap
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import combinations
from pathlib import Path
from typing import Any, Literal

import numpy as np
import polars as pl
from scipy.stats import kurtosis as sp_kurtosis
from scipy.stats import norm, skew as sp_skew

from quant_core.schemas import StrategyQualificationReport
from quant_core.strategies.base import CausalStrategy, TargetAllocation

PriceMode = Literal["open", "vwap"]

_LOT = 100
_ADV_PARTICIPATION = 0.05
_ADV_WINDOW = 20
_COMMISSION = 5.0 / 10_000.0
_SLIPPAGE = 8.0 / 10_000.0
_STAMP_STOCK_SELL = 5.0 / 10_000.0
_TRADING_DAYS = 252
_OOS_BOUNDARY = date(2026, 2, 1)


def oos_window_forbidden(is_end: date, allow_oos_override: bool) -> bool:
    """True when an in-sample window crosses the paper-trading OOS boundary."""
    return is_end >= _OOS_BOUNDARY and not allow_oos_override


# ---------------------------------------------------------------------------
# Static lookahead scan
# ---------------------------------------------------------------------------


def _is_negative_shift_arg(node: ast.AST) -> bool:
    """True for literals < 0 and for the `-k` / `-1` unary-minus shape."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value) < 0
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        operand = node.operand
        if isinstance(operand, ast.Constant) and isinstance(operand.value, (int, float)) and not isinstance(operand.value, bool):
            return float(operand.value) > 0
        return True
    return False


class _LookaheadVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.findings: list[str] = []

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node.func)
        if name == "shift":
            args = list(node.args)
            for kw in node.keywords:
                if kw.arg in (None, "n", "periods", "offset"):
                    args.append(kw.value)
            if any(_is_negative_shift_arg(arg) for arg in args):
                self.findings.append(f"L{node.lineno}: .shift(-k) negative offset (lookahead)")
        elif name in {"bfill", "backward_fill"}:
            self.findings.append(f"L{node.lineno}: .{name}() backward fill (lookahead)")
        elif name == "lead":
            self.findings.append(f"L{node.lineno}: .lead( (lookahead)")
        for kw in node.keywords:
            if (
                kw.arg == "strategy"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == "backward"
            ):
                self.findings.append(f"L{node.lineno}: strategy='backward' (lookahead)")
        self.generic_visit(node)


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _source_text(target: type[CausalStrategy] | Path | str) -> str:
    if isinstance(target, type):
        return textwrap.dedent(inspect.getsource(target))
    if isinstance(target, Path):
        return target.read_text(encoding="utf-8")
    path = Path(target)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    try:
        module = importlib.import_module(target)
    except Exception:
        return target
    try:
        return textwrap.dedent(inspect.getsource(module))
    except (OSError, TypeError):
        return target


def static_lookahead_scan(target: type[CausalStrategy] | Path | str) -> list[str]:
    """AST-scan strategy source for negative shifts, backward fills, and leads."""
    try:
        source = _source_text(target)
    except (OSError, TypeError) as exc:
        return [f"unreadable strategy source: {exc}"]
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]
    visitor = _LookaheadVisitor()
    visitor.visit(tree)
    return visitor.findings


# ---------------------------------------------------------------------------
# Bars and target comparison
# ---------------------------------------------------------------------------


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _finite(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y"}


def prepare_bars(bars: pl.DataFrame) -> pl.DataFrame:
    """Cast dates and alias volume without dropping strategy-facing columns."""
    if bars.is_empty():
        return bars
    frame = bars
    if frame["trade_date"].dtype != pl.Date:
        frame = frame.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
    if "symbol" in frame.columns:
        frame = frame.with_columns(pl.col("symbol").cast(pl.Utf8))
    extra: list[pl.Expr] = []
    if "volume" not in frame.columns and "volume_shares" in frame.columns:
        extra.append(pl.col("volume_shares").alias("volume"))
    if "volume_shares" not in frame.columns and "volume" in frame.columns:
        extra.append(pl.col("volume").alias("volume_shares"))
    if extra:
        frame = frame.with_columns(extra)
    sort_cols = ["trade_date", "symbol"] if "symbol" in frame.columns else ["trade_date"]
    return frame.sort(sort_cols)


def _warmup_sessions(strategy: Any) -> int:
    params = getattr(strategy, "params", None) or {}
    explicit = params.get("warmup_days", params.get("min_history"))
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and explicit > 0:
        return int(explicit)
    best = 0
    for key, value in params.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        lowered = key.lower()
        if any(token in lowered for token in ("window", "lookback", "span", "period", "warmup", "slow", "fast")):
            best = max(best, int(abs(value)))
    return best


def _evenly_spaced(dates: list[date], n_dates: int) -> list[date]:
    if n_dates <= 0 or not dates:
        return []
    if len(dates) <= n_dates:
        return list(dates)
    if n_dates == 1:
        return [dates[len(dates) // 2]]
    indexes: list[int] = []
    seen: set[int] = set()
    last = len(dates) - 1
    for step in range(n_dates):
        idx = int(round(step * last / (n_dates - 1)))
        if idx not in seen:
            seen.add(idx)
            indexes.append(idx)
    return [dates[idx] for idx in indexes]


def _numeric_fields(target: TargetAllocation) -> dict[str, float]:
    fields = {
        "target_weight": _finite(target.target_weight),
        "score": _finite(target.score),
        "limit_guard_pct": _finite(target.limit_guard_pct),
    }
    if target.stop_loss_pct is not None:
        fields["stop_loss_pct"] = _finite(target.stop_loss_pct)
    if target.take_profit_pct is not None:
        fields["take_profit_pct"] = _finite(target.take_profit_pct)
    for key, value in (target.indicators or {}).items():
        fields[f"ind:{key}"] = _finite(value)
    return fields


def _max_allocation_diff(left: list[TargetAllocation], right: list[TargetAllocation]) -> float:
    left_map = {item.symbol: item for item in left}
    right_map = {item.symbol: item for item in right}
    max_diff = 0.0
    for symbol in set(left_map) | set(right_map):
        a = left_map.get(symbol)
        b = right_map.get(symbol)
        if a is None or b is None:
            present = a or b
            assert present is not None
            max_diff = max(max_diff, abs(_finite(present.target_weight)), abs(_finite(present.score)), 1.0)
            continue
        if a.asset_type != b.asset_type:
            max_diff = max(max_diff, 1.0)
        a_fields = _numeric_fields(a)
        b_fields = _numeric_fields(b)
        for key in set(a_fields) | set(b_fields):
            max_diff = max(max_diff, abs(a_fields.get(key, 0.0) - b_fields.get(key, 0.0)))
    return max_diff


def _mutate_future(bars: pl.DataFrame, as_of: date) -> pl.DataFrame:
    future = pl.col("trade_date") > as_of
    exprs: list[pl.Expr] = []
    for column in ("open", "high", "low", "close", "volume", "volume_shares"):
        if column in bars.columns:
            exprs.append(pl.when(future).then(pl.col(column).cast(pl.Float64) * 10.0).otherwise(pl.col(column)).alias(column))
    return bars.with_columns(exprs) if exprs else bars


def verify_prefix_invariance(
    strategy: CausalStrategy,
    bars: pl.DataFrame,
    start_date: date,
    end_date: date,
    n_dates: int = 25,
    tol: float = 1e-12,
) -> tuple[bool, float, int, list[str]]:
    """Compare prefix, full-future, and post-date shocked panels on evenly spaced sessions.

    Returns `(passed, max_abs_diff, dates_tested, reasons)`.
    """
    frame = prepare_bars(bars)
    if frame.is_empty() or "trade_date" not in frame.columns:
        return False, 1e9, 0, ["empty bar panel"]
    calendar = [_as_date(value) for value in frame["trade_date"].unique().sort().to_list()]
    window = [item for item in calendar if start_date <= item <= end_date]
    warmup = _warmup_sessions(strategy)
    eligible = window[warmup:] if 0 < warmup < len(window) else window
    if not eligible:
        eligible = window
    sample = _evenly_spaced(eligible, n_dates)
    max_diff = 0.0
    reasons: list[str] = []
    for as_of in sample:
        prefix = frame.filter(pl.col("trade_date") <= as_of)
        mutated = _mutate_future(frame, as_of)
        try:
            causal = strategy.generate_targets(prefix, as_of)
            full = strategy.generate_targets(frame, as_of)
            shocked = strategy.generate_targets(mutated, as_of)
        except Exception as exc:
            reasons.append(f"{as_of.isoformat()}: generate_targets raised {exc}")
            max_diff = 1e9
            continue
        diff = max(_max_allocation_diff(causal, full), _max_allocation_diff(causal, shocked))
        if diff > max_diff:
            max_diff = diff
        if diff > tol and len(reasons) < 8:
            reasons.append(f"{as_of.isoformat()}: max_abs_diff={diff:.3e} > tol={tol:.1e}")
    if not math.isfinite(max_diff):
        max_diff = 1e9
    passed = bool(sample) and max_diff <= tol and not any("raised" in item for item in reasons)
    if not sample:
        reasons.append("no trading dates inside the IS window")
    return passed, float(max_diff), len(sample), reasons


# ---------------------------------------------------------------------------
# Performance statistics
# ---------------------------------------------------------------------------


def _max_drawdown_pct(nav: np.ndarray) -> float:
    if nav.size == 0:
        return 0.0
    peak = np.maximum.accumulate(nav)
    drawdown = np.divide(nav, peak, out=np.zeros_like(nav), where=peak > 0) - 1.0
    return float(drawdown.min() * 100.0)


def _annualized_return_pct(start_nav: float, end_nav: float, n_sessions: int) -> float:
    if n_sessions <= 0 or start_nav <= 0 or end_nav <= 0:
        return -100.0 if end_nav <= 0 < start_nav else 0.0
    growth = end_nav / start_nav
    return float((growth ** (_TRADING_DAYS / n_sessions) - 1.0) * 100.0)


def _sharpe(returns: np.ndarray) -> float:
    if returns.size < 2:
        return 0.0
    mu = float(np.mean(returns))
    sigma = float(np.std(returns, ddof=1))
    if sigma < 1e-15:
        if mu > 0:
            return 1e6
        if mu < 0:
            return -1e6
        return 0.0
    return mu / sigma * math.sqrt(_TRADING_DAYS)


def _sortino(returns: np.ndarray) -> float:
    if returns.size == 0:
        return 0.0
    mu = float(np.mean(returns))
    downside = np.minimum(returns, 0.0)
    deviation = float(math.sqrt(np.mean(downside**2)))
    if deviation < 1e-15:
        return _sharpe(returns) if mu > 0 else 0.0
    return mu / deviation * math.sqrt(_TRADING_DAYS)


def _calmar(ann_return_pct: float, max_dd_pct: float) -> float:
    depth = abs(max_dd_pct) / 100.0
    ann = ann_return_pct / 100.0
    if depth < 1e-12:
        return 0.0
    return float(ann / depth)


def _win_rate_pct(returns: np.ndarray) -> float:
    if returns.size == 0:
        return 0.0
    return float(np.mean(returns > 0.0) * 100.0)


def _daily_sharpe(returns: np.ndarray) -> float:
    clean = np.asarray(returns, dtype=float)
    clean = clean[np.isfinite(clean)]
    if clean.size < 2:
        return 0.0
    mu = float(np.mean(clean))
    sigma = float(np.std(clean, ddof=1))
    if sigma < 1e-15:
        if mu > 0:
            return 1e6
        if mu < 0:
            return -1e6
        return 0.0
    return mu / sigma


def _empty_backtest(initial_capital: float) -> dict[str, Any]:
    return {
        "dates": [],
        "nav_series": [],
        "daily_returns": [],
        "benchmark_returns": [],
        "ann_return_pct": 0.0,
        "benchmark_ann_pct": 0.0,
        "excess_ann_pct": 0.0,
        "sharpe": 0.0,
        "sortino": 0.0,
        "max_dd_pct": 0.0,
        "calmar": 0.0,
        "win_rate_pct": 0.0,
        "turnover_ann": 0.0,
        "buy_fill_rate_pct": 100.0,
        "attempted_buys": 0,
        "filled_buys": 0,
        "unbuyable_limit_up_count": 0,
        "unsellable_limit_down_count": 0,
        "limit_guard_rejected_count": 0,
        "initial_capital": initial_capital,
    }


# ---------------------------------------------------------------------------
# Strictly causal T+1 simulator
# ---------------------------------------------------------------------------


@dataclass
class _Position:
    shares: int
    sellable: int
    avg_cost: float
    entry_price: float
    asset_type: str = "ETF"
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None


@dataclass
class _Bar:
    open: float
    high: float
    low: float
    close: float
    vwap: float
    volume: float
    adj_factor: float
    pre_close: float
    up_limit: float
    down_limit: float
    suspended: bool


def _row_to_bar(row: dict[str, Any]) -> _Bar:
    open_px = _finite(row.get("open"))
    high_px = _finite(row.get("high"), open_px)
    low_px = _finite(row.get("low"), open_px)
    close_px = _finite(row.get("close"), open_px)
    vwap = _finite(row.get("vwap"))
    if vwap <= 0:
        vwap = (open_px + high_px + low_px + close_px) / 4.0 if close_px > 0 else open_px
    volume = _finite(row.get("volume"), _finite(row.get("volume_shares")))
    if volume < 0:
        volume = 0.0
    suspended = _flag(row.get("is_suspended")) or (volume <= 0 and "volume" in row and row.get("volume") is not None)
    # Missing volume column is not a halt; a recorded zero print is.
    if row.get("volume") is None and row.get("volume_shares") is None:
        suspended = _flag(row.get("is_suspended"))
        volume = 1e12
    return _Bar(
        open=open_px,
        high=high_px,
        low=low_px,
        close=close_px,
        vwap=vwap,
        volume=volume,
        adj_factor=_finite(row.get("adj_factor"), 1.0) or 1.0,
        pre_close=_finite(row.get("pre_close")),
        up_limit=_finite(row.get("up_limit")),
        down_limit=_finite(row.get("down_limit")),
        suspended=suspended,
    )


def _index_panel(frame: pl.DataFrame) -> tuple[list[date], dict[date, dict[str, _Bar]]]:
    by_date: dict[date, dict[str, _Bar]] = {}
    if frame.is_empty():
        return [], by_date
    for row in frame.iter_rows(named=True):
        session = _as_date(row["trade_date"])
        symbol = str(row.get("symbol") or row.get("listing_id") or "")
        if not symbol:
            continue
        by_date.setdefault(session, {})[symbol] = _row_to_bar(row)
    return sorted(by_date), by_date


def _price_at_limit(price: float, limit: float, *, side: str) -> bool:
    if limit <= 0 or price <= 0:
        return False
    if side == "up":
        return price >= limit - 0.011
    return price <= limit + 0.011


def _limit_up(bar: _Bar) -> bool:
    if bar.up_limit <= 0:
        return False
    return _price_at_limit(bar.open, bar.up_limit, side="up") or _price_at_limit(bar.low, bar.up_limit, side="up")


def _limit_down(bar: _Bar) -> bool:
    if bar.down_limit <= 0:
        return False
    return _price_at_limit(bar.open, bar.down_limit, side="down") or _price_at_limit(bar.high, bar.down_limit, side="down")


def _fill_price(bar: _Bar, mode: PriceMode) -> float:
    raw = bar.vwap if mode == "vwap" else bar.open
    if raw <= 0:
        raw = bar.open or bar.close
    if bar.up_limit > 0:
        raw = min(raw, bar.up_limit)
    if bar.down_limit > 0:
        raw = max(raw, bar.down_limit)
    return raw


def _reference_close(symbol: str, today: dict[str, _Bar], prev: dict[str, _Bar]) -> float:
    bar = today.get(symbol)
    if bar is not None and bar.close > 0 and not bar.suspended:
        return bar.close
    if bar is not None and bar.close > 0:
        return bar.close
    previous = prev.get(symbol)
    return previous.close if previous is not None else 0.0


def _lot_buy(quantity: float) -> int:
    if quantity <= 0:
        return 0
    return int(math.floor(quantity + 1e-9) // _LOT * _LOT)


def _lot_sell(quantity: float, position: int) -> int:
    if quantity <= 0 or position <= 0:
        return 0
    wanted = int(math.floor(quantity + 1e-9))
    if wanted >= position:
        return position
    return wanted // _LOT * _LOT


def _adv_cap_shares(adv: float) -> int:
    if adv <= 0:
        return 0
    return _lot_buy(adv * _ADV_PARTICIPATION)


@dataclass
class _Targets:
    weight: dict[str, float] = field(default_factory=dict)
    asset_type: dict[str, str] = field(default_factory=dict)
    guard: dict[str, float] = field(default_factory=dict)
    stop: dict[str, float | None] = field(default_factory=dict)
    take: dict[str, float | None] = field(default_factory=dict)


def _compile_targets(targets: list[TargetAllocation] | None) -> _Targets | None:
    if targets is None:
        return None
    compiled = _Targets()
    for item in targets:
        weight = max(0.0, _finite(item.target_weight))
        compiled.weight[item.symbol] = compiled.weight.get(item.symbol, 0.0) + weight
        compiled.asset_type[item.symbol] = item.asset_type or "ETF"
        compiled.guard[item.symbol] = _finite(item.limit_guard_pct, 0.025)
        compiled.stop[item.symbol] = item.stop_loss_pct
        compiled.take[item.symbol] = item.take_profit_pct
    total = sum(compiled.weight.values())
    if total > 1.0 + 1e-12:
        scale = 1.0 / total
        compiled.weight = {symbol: weight * scale for symbol, weight in compiled.weight.items()}
    return compiled


def _apply_corporate_actions(
    cash: float,
    positions: dict[str, _Position],
    today: dict[str, _Bar],
    prev: dict[str, _Bar],
) -> float:
    """Keep economic value continuous when the hfq `adj_factor` jumps.

    A factor increase is treated as a cash dividend (raw price drops, cash is credited).
    A factor decrease scales share count (split / consolidation).
    """
    for symbol, pos in list(positions.items()):
        previous = prev.get(symbol)
        current = today.get(symbol)
        if previous is None or current is None or pos.shares <= 0:
            continue
        prev_adj = previous.adj_factor or 1.0
        adj = current.adj_factor or 1.0
        prev_close = previous.close
        if prev_adj <= 0 or adj <= 0 or prev_close <= 0:
            continue
        ratio = adj / prev_adj
        if ratio > 1.0 + 1e-8:
            dividend = prev_close * (1.0 - prev_adj / adj)
            if dividend > 0:
                cash += pos.shares * dividend
                pos.entry_price *= prev_adj / adj
                pos.avg_cost *= prev_adj / adj
        elif ratio < 1.0 - 1e-8:
            multiplier = prev_adj / adj
            pos.shares = max(0, int(round(pos.shares * multiplier)))
            pos.sellable = max(0, min(pos.shares, int(round(pos.sellable * multiplier))))
            if multiplier > 0:
                pos.entry_price /= multiplier
                pos.avg_cost /= multiplier
            if pos.shares <= 0:
                positions.pop(symbol, None)
    return cash


def _mark_nav(cash: float, positions: dict[str, _Position], today: dict[str, _Bar], prev: dict[str, _Bar]) -> float:
    nav = cash
    for symbol, pos in positions.items():
        nav += pos.shares * _reference_close(symbol, today, prev)
    return nav


def simulate_is_backtest(
    strategy: CausalStrategy,
    bars: pl.DataFrame,
    start_date: date,
    end_date: date,
    *,
    price_mode: PriceMode = "open",
    initial_capital: float = 1_000_000.0,
) -> dict[str, Any]:
    """Strictly causal T+1 simulator (T close signal, T+1 open/VWAP fill).

    Enforces the T+1 sell lock, limit-up buy rejects, limit-down sell defers,
    suspension skips, per-order limit guards, a 5% ADV cap, 100-share lots,
    ETF zero stamp duty versus 5 bps stock sell stamp, 5 bps commission,
    8 bps slippage, `adj_factor` dividend continuity, and stop / take-profit.
    """
    if price_mode not in {"open", "vwap"}:
        raise ValueError("price_mode must be 'open' or 'vwap'")
    if isinstance(strategy, type):
        strategy = strategy()
    frame = prepare_bars(bars)
    calendar, by_date = _index_panel(frame)
    window = [item for item in calendar if start_date <= item <= end_date]
    if not window:
        return _empty_backtest(initial_capital)

    prev: dict[str, _Bar] = {}
    volume_hist: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=_ADV_WINDOW))
    for session in calendar:
        if session >= window[0]:
            break
        for symbol, bar in by_date[session].items():
            prev[symbol] = bar
            if bar.volume > 0:
                volume_hist[symbol].append(bar.volume)

    cash = float(initial_capital)
    positions: dict[str, _Position] = {}
    carried_targets: list[TargetAllocation] | None = None
    carried_exits: set[str] = set()
    dates: list[date] = []
    nav_series: list[float] = []
    strategy_returns: list[float] = []
    benchmark_returns: list[float] = []
    traded_notional = 0.0
    attempted_buys = 0
    filled_buys = 0
    limit_up_rejects = 0
    limit_down_defers = 0
    guard_rejects = 0

    for index, session in enumerate(window):
        today = by_date.get(session, {})
        cash = _apply_corporate_actions(cash, positions, today, prev)
        bench_samples: list[float] = []
        for symbol, bar in today.items():
            previous = prev.get(symbol)
            if previous is None or previous.close <= 0 or previous.adj_factor <= 0 or bar.close <= 0:
                continue
            bench_samples.append((bar.close * bar.adj_factor) / (previous.close * previous.adj_factor) - 1.0)
        benchmark_returns.append(float(np.mean(bench_samples)) if bench_samples else 0.0)

        if carried_targets is not None or carried_exits:
            cash, traded, buy_stats = _execute_orders(
                cash,
                positions,
                today,
                prev,
                volume_hist,
                carried_targets,
                carried_exits,
                price_mode,
            )
            traded_notional += traded
            attempted_buys += buy_stats[0]
            filled_buys += buy_stats[1]
            limit_up_rejects += buy_stats[2]
            limit_down_defers += buy_stats[3]
            guard_rejects += buy_stats[4]

        nav = _mark_nav(cash, positions, today, prev)
        previous_nav = nav_series[-1] if nav_series else float(initial_capital)
        strategy_returns.append(nav / previous_nav - 1.0 if previous_nav > 0 else 0.0)
        nav_series.append(nav)
        dates.append(session)

        for pos in positions.values():
            pos.sellable = pos.shares

        exits: set[str] = set()
        for symbol, pos in positions.items():
            price = _reference_close(symbol, today, prev)
            if pos.entry_price <= 0 or price <= 0:
                continue
            if pos.stop_loss_pct is not None and price <= pos.entry_price * (1.0 - pos.stop_loss_pct):
                exits.add(symbol)
            if pos.take_profit_pct is not None and price >= pos.entry_price * (1.0 + pos.take_profit_pct):
                exits.add(symbol)

        if strategy.should_rebalance(window, index):
            causal = frame.filter(pl.col("trade_date") <= session)
            weights = _current_weights(positions, nav, today, prev)
            carried_targets = list(strategy.generate_targets(causal, session, weights) or [])
        else:
            carried_targets = None
        carried_exits = exits

        for symbol, bar in today.items():
            prev[symbol] = bar
            if bar.volume > 0 and bar.volume < 1e11:
                volume_hist[symbol].append(bar.volume)

    nav_arr = np.asarray(nav_series, dtype=float)
    ret_arr = np.asarray(strategy_returns, dtype=float)
    bench_arr = np.asarray(benchmark_returns, dtype=float)
    ann = _annualized_return_pct(initial_capital, float(nav_arr[-1]), len(nav_arr))
    bench_nav = float(initial_capital * np.prod(1.0 + bench_arr))
    bench_ann = _annualized_return_pct(initial_capital, bench_nav, len(bench_arr))
    max_dd = _max_drawdown_pct(nav_arr)
    sharpe = _sharpe(ret_arr)
    years = max(len(nav_arr) / _TRADING_DAYS, 1.0 / _TRADING_DAYS)
    avg_nav = float(np.mean(nav_arr)) if nav_arr.size else initial_capital
    turnover_ann = ((traded_notional / 2.0) / avg_nav / years) if avg_nav > 0 else 0.0
    fill_rate = 100.0 * filled_buys / attempted_buys if attempted_buys else 100.0
    return {
        "dates": dates,
        "nav_series": [float(item) for item in nav_arr],
        "daily_returns": [float(item) for item in ret_arr],
        "benchmark_returns": [float(item) for item in bench_arr],
        "ann_return_pct": float(ann),
        "benchmark_ann_pct": float(bench_ann),
        "excess_ann_pct": float(ann - bench_ann),
        "sharpe": float(sharpe),
        "sortino": float(_sortino(ret_arr)),
        "max_dd_pct": float(max_dd),
        "calmar": float(_calmar(ann, max_dd)),
        "win_rate_pct": float(_win_rate_pct(ret_arr)),
        "turnover_ann": float(turnover_ann),
        "buy_fill_rate_pct": float(fill_rate),
        "attempted_buys": int(attempted_buys),
        "filled_buys": int(filled_buys),
        "unbuyable_limit_up_count": int(limit_up_rejects),
        "unsellable_limit_down_count": int(limit_down_defers),
        "limit_guard_rejected_count": int(guard_rejects),
    }


def _current_weights(
    positions: dict[str, _Position],
    nav: float,
    today: dict[str, _Bar],
    prev: dict[str, _Bar],
) -> dict[str, float]:
    if nav <= 0:
        return {}
    return {
        symbol: pos.shares * _reference_close(symbol, today, prev) / nav
        for symbol, pos in positions.items()
        if pos.shares > 0
    }


def _mean_adv(volume_hist: dict[str, deque[float]], symbol: str, today_volume: float) -> float:
    history = volume_hist.get(symbol)
    if history:
        return float(np.mean(history))
    return today_volume if today_volume > 0 else 0.0


def _execute_orders(
    cash: float,
    positions: dict[str, _Position],
    today: dict[str, _Bar],
    prev: dict[str, _Bar],
    volume_hist: dict[str, deque[float]],
    targets: list[TargetAllocation] | None,
    exits: set[str],
    price_mode: PriceMode,
) -> tuple[float, float, tuple[int, int, int, int, int]]:
    compiled = _compile_targets(targets)
    if compiled is not None:
        for symbol in exits:
            compiled.weight[symbol] = 0.0
    nav = _mark_nav(cash, positions, today, prev)
    symbols = set(positions)
    if compiled is not None:
        symbols |= set(compiled.weight)
    elif exits:
        symbols = set(exits)
    traded = 0.0
    attempted = filled = limit_up = limit_down = guards = 0

    def desired_shares(symbol: str, fill: float) -> int | None:
        if compiled is None:
            if symbol in exits:
                return 0
            return None
        weight = compiled.weight.get(symbol, 0.0)
        if fill <= 0 or nav <= 0 or weight <= 0:
            return 0
        return _lot_buy(weight * nav / fill)

    # Sells first so proceeds fund the same-session buys.
    for symbol in sorted(symbols):
        pos = positions.get(symbol)
        if pos is None or pos.shares <= 0:
            continue
        bar = today.get(symbol)
        if bar is None or bar.suspended or _fill_price(bar, price_mode) <= 0:
            continue
        fill = _fill_price(bar, price_mode)
        target_shares = desired_shares(symbol, fill)
        if target_shares is None or target_shares >= pos.shares:
            continue
        sell_qty = _lot_sell(pos.shares - target_shares, pos.shares)
        sell_qty = min(sell_qty, pos.sellable)
        if sell_qty <= 0:
            continue
        if _limit_down(bar):
            limit_down += 1
            continue
        adv_cap = _adv_cap_shares(_mean_adv(volume_hist, symbol, bar.volume))
        if adv_cap <= 0:
            continue
        if sell_qty > adv_cap:
            sell_qty = adv_cap if adv_cap >= pos.shares or target_shares == 0 else _lot_sell(adv_cap, pos.shares)
        if sell_qty <= 0:
            continue
        sell_px = fill * (1.0 - _SLIPPAGE)
        stamp = _STAMP_STOCK_SELL if pos.asset_type == "STOCK" else 0.0
        proceeds = sell_qty * sell_px
        cash += proceeds - proceeds * (_COMMISSION + stamp)
        traded += sell_qty * fill
        pos.shares -= sell_qty
        pos.sellable -= sell_qty
        if pos.shares <= 0:
            positions.pop(symbol, None)

    nav = _mark_nav(cash, positions, today, prev)
    if compiled is None:
        return cash, traded, (attempted, filled, limit_up, limit_down, guards)

    for symbol, weight in sorted(compiled.weight.items()):
        if weight <= 0:
            continue
        bar = today.get(symbol)
        previous = prev.get(symbol)
        fill = _fill_price(bar, price_mode) if bar is not None else 0.0
        target_shares = 0 if fill <= 0 or nav <= 0 else _lot_buy(weight * nav / fill)
        current = positions.get(symbol).shares if symbol in positions else 0
        buy_qty = target_shares - current
        if buy_qty < _LOT:
            continue
        attempted += 1
        if bar is None or bar.suspended:
            continue
        if _limit_up(bar):
            limit_up += 1
            continue
        prev_close = bar.pre_close if bar.pre_close > 0 else (previous.close if previous else 0.0)
        guard = compiled.guard.get(symbol, 0.025)
        if prev_close > 0 and bar.open > prev_close * (1.0 + guard) + 1e-8:
            guards += 1
            continue
        adv_cap = _adv_cap_shares(_mean_adv(volume_hist, symbol, bar.volume))
        buy_qty = min(buy_qty, adv_cap)
        buy_qty = _lot_buy(buy_qty)
        unit = fill * (1.0 + _SLIPPAGE) * (1.0 + _COMMISSION)
        affordable = _lot_buy(cash / unit) if unit > 0 else 0
        buy_qty = min(buy_qty, affordable)
        if buy_qty < _LOT:
            continue
        buy_px = fill * (1.0 + _SLIPPAGE)
        notional = buy_qty * buy_px
        fee = notional * _COMMISSION
        cash -= notional + fee
        traded += buy_qty * fill
        pos = positions.get(symbol)
        if pos is None:
            positions[symbol] = _Position(
                shares=buy_qty,
                sellable=0,
                avg_cost=buy_px,
                entry_price=buy_px,
                asset_type=compiled.asset_type.get(symbol, "ETF"),
                stop_loss_pct=compiled.stop.get(symbol),
                take_profit_pct=compiled.take.get(symbol),
            )
        else:
            total_cost = pos.avg_cost * pos.shares + buy_px * buy_qty
            pos.shares += buy_qty
            pos.avg_cost = total_cost / pos.shares if pos.shares else buy_px
            if compiled.stop.get(symbol) is not None:
                pos.stop_loss_pct = compiled.stop.get(symbol)
            if compiled.take.get(symbol) is not None:
                pos.take_profit_pct = compiled.take.get(symbol)
            pos.asset_type = compiled.asset_type.get(symbol, pos.asset_type)
        filled += 1
    return cash, traded, (attempted, filled, limit_up, limit_down, guards)


# ---------------------------------------------------------------------------
# CPCV PBO + Deflated Sharpe
# ---------------------------------------------------------------------------


def _moments(returns: np.ndarray) -> tuple[float, float]:
    if returns.size < 4 or float(np.std(returns)) < 1e-15:
        return 0.0, 3.0
    skewness = float(sp_skew(returns, bias=False))
    ordinary_kurtosis = float(sp_kurtosis(returns, fisher=False, bias=False))
    if not math.isfinite(skewness):
        skewness = 0.0
    if not math.isfinite(ordinary_kurtosis) or ordinary_kurtosis < 1.0:
        ordinary_kurtosis = 3.0
    return skewness, ordinary_kurtosis


def _deflated_sharpe(sharpe_daily: float, n_obs: int, n_trials: int, trial_sr_std: float, skewness: float, kurt: float) -> float:
    """Bailey & López de Prado deflated Sharpe ratio (probability SR > expected max)."""
    if n_obs < 2 or not math.isfinite(sharpe_daily):
        return 0.0
    benchmark = 0.0
    if n_trials > 1 and trial_sr_std > 0 and math.isfinite(trial_sr_std):
        gamma = float(np.euler_gamma)
        benchmark = trial_sr_std * ((1.0 - gamma) * float(norm.isf(1.0 / n_trials)) + gamma * float(norm.isf(1.0 / (n_trials * math.e))))
    variance = 1.0 - skewness * sharpe_daily + (kurt - 1.0) * sharpe_daily**2 / 4.0
    if variance <= 0 or not math.isfinite(variance):
        return 0.0
    z_score = (sharpe_daily - benchmark) * math.sqrt(n_obs - 1) / math.sqrt(variance)
    if not math.isfinite(z_score):
        return 0.0
    return float(norm.cdf(z_score))


def _contiguous_blocks(indexes: np.ndarray) -> list[np.ndarray]:
    if indexes.size == 0:
        return []
    ordered = np.sort(indexes.astype(int))
    cuts = np.flatnonzero(np.diff(ordered) != 1) + 1
    return np.split(ordered, cuts)


def compute_cpcv_and_dsr(
    daily_returns: list[float] | np.ndarray,
    *,
    n_groups: int = 6,
    k_test: int = 2,
    embargo_days: int = 5,
    n_trials: int = 5,
) -> tuple[float, float]:
    """Purged combinatorial PBO over C(n_groups, k_test) splits plus the deflated Sharpe ratio.

    PBO is the fraction of embargo-purged OOS paths whose Sharpe is non-positive.
    DSR uses the full-sample daily Sharpe, the dispersion of purged IS Sharpes as the
    trial-SR standard deviation, and `n_trials` as the multiple-testing count.
    """
    returns = np.asarray(daily_returns, dtype=float)
    returns = returns[np.isfinite(returns)]
    n_obs = int(returns.size)
    if n_obs < max(n_groups * 2, 4) or k_test <= 0 or k_test >= n_groups:
        return 1.0, 0.0
    folds = np.array_split(np.arange(n_obs), n_groups)
    is_sharpes: list[float] = []
    oos_sharpes: list[float] = []
    for combo in combinations(range(n_groups), k_test):
        test_idx = np.concatenate([folds[i] for i in combo])
        embargo = np.zeros(n_obs, dtype=bool)
        for block in _contiguous_blocks(test_idx):
            start = int(block[0])
            end = int(block[-1])
            embargo[max(0, start - embargo_days) : start] = True
            embargo[end + 1 : min(n_obs, end + 1 + embargo_days)] = True
        test_mask = np.zeros(n_obs, dtype=bool)
        test_mask[test_idx] = True
        train_idx = np.flatnonzero(~(test_mask | embargo))
        is_sharpes.append(_daily_sharpe(returns[train_idx]))
        oos_sharpes.append(_daily_sharpe(returns[test_idx]))
    oos = np.asarray(oos_sharpes, dtype=float)
    finite_oos = oos[np.isfinite(oos)]
    pbo = float(np.mean(finite_oos <= 0.0)) if finite_oos.size else 1.0
    is_arr = np.asarray(is_sharpes, dtype=float)
    is_arr = is_arr[np.isfinite(is_arr)]
    trial_std = float(np.std(is_arr, ddof=1)) if is_arr.size >= 2 else 0.0
    skewness, kurt = _moments(returns)
    dsr = _deflated_sharpe(_daily_sharpe(returns), n_obs, max(int(n_trials), 1), trial_std, skewness, kurt)
    return float(min(max(pbo, 0.0), 1.0)), float(min(max(dsr, 0.0), 1.0))


# ---------------------------------------------------------------------------
# Parameter perturbation and qualification
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float, np.integer, np.floating))


def _perturb_value(value: Any, sign: float, delta: float) -> Any:
    updated = float(value) * (1.0 + sign * delta)
    if isinstance(value, (int, np.integer)):
        bumped = int(round(updated))
        if bumped == int(value):
            bumped = int(value) + (1 if sign > 0 else -1)
        return bumped
    if updated == float(value):
        updated = float(value) + sign * delta
    return float(updated)


def _sharpe_ratio(base_sharpe: float, perturbed_sharpe: float) -> float:
    if not math.isfinite(base_sharpe) or not math.isfinite(perturbed_sharpe):
        return 0.0
    if base_sharpe > 1e-9:
        return float(perturbed_sharpe / base_sharpe)
    return 1.0 if perturbed_sharpe >= base_sharpe else 0.0


def test_parameter_perturbation(
    strategy_cls: type[CausalStrategy],
    base_params: dict[str, Any],
    bars: pl.DataFrame,
    start_date: date,
    end_date: date,
    *,
    base_sharpe: float,
    delta: float = 0.20,
) -> tuple[float, dict[str, float]]:
    """Perturb each numeric parameter by ±delta and return `(min_ratio, detail_map)`."""
    detail: dict[str, float] = {}
    ratios: list[float] = []
    params = dict(base_params or {})
    for name, value in params.items():
        if not _is_number(value):
            continue
        for sign, label in ((1.0, f"+{delta:.0%}"), (-1.0, f"-{delta:.0%}")):
            trial = dict(params)
            trial[name] = _perturb_value(value, sign, delta)
            key = f"{name}:{label}"
            try:
                result = simulate_is_backtest(strategy_cls(trial), bars, start_date, end_date, price_mode="open")
                ratio = _sharpe_ratio(base_sharpe, float(result["sharpe"]))
            except Exception:
                ratio = 0.0
            detail[key] = float(ratio)
            ratios.append(ratio)
    if not ratios:
        return 1.0, detail
    return float(min(ratios)), detail


def _indicator_rules(strategy: CausalStrategy) -> list[str]:
    summary = getattr(strategy, "indicator_summary", "") or ""
    lines = [line.strip(" -*\t") for line in str(summary).splitlines() if line.strip()]
    return lines


def qualify_strategy(
    strategy_cls: type[CausalStrategy],
    base_params: dict[str, Any],
    bars: pl.DataFrame,
    *,
    is_start: date = date(2024, 2, 1),
    is_end: date = date(2026, 1, 31),
    n_trials: int = 5,
    run_perturbation: bool = True,
) -> tuple[StrategyQualificationReport, dict[str, Any]]:
    """Run the hard qualification gates and return the report plus diagnostic detail."""
    params = dict(base_params or {})
    strategy = strategy_cls(params)
    findings = static_lookahead_scan(strategy_cls)
    prefix_ok, prefix_diff, prefix_n, prefix_reasons = verify_prefix_invariance(
        strategy, bars, is_start, is_end
    )
    open_bt = simulate_is_backtest(strategy, bars, is_start, is_end, price_mode="open")
    vwap_bt = simulate_is_backtest(strategy, bars, is_start, is_end, price_mode="vwap")
    pbo, dsr = compute_cpcv_and_dsr(open_bt["daily_returns"], n_trials=n_trials)
    if run_perturbation:
        min_ratio, perturb_detail = test_parameter_perturbation(
            strategy_cls,
            params,
            bars,
            is_start,
            is_end,
            base_sharpe=float(open_bt["sharpe"]),
        )
    else:
        min_ratio, perturb_detail = 1.0, {}

    reasons: list[str] = []
    if findings:
        reasons.append("static_lookahead: " + "; ".join(findings[:6]))
    if not prefix_ok:
        reasons.append(
            f"prefix_invariance failed max_abs_diff={prefix_diff:.3e} dates={prefix_n}"
        )
    if float(open_bt["buy_fill_rate_pct"]) < 92.0:
        reasons.append(f"buy_fill_rate_pct {open_bt['buy_fill_rate_pct']:.2f} < 92")
    if float(open_bt["sharpe"]) < 0.70:
        reasons.append(f"is_sharpe {open_bt['sharpe']:.3f} < 0.70")
    if float(open_bt["max_dd_pct"]) < -25.0:
        reasons.append(f"is_max_dd_pct {open_bt['max_dd_pct']:.2f} < -25")
    if float(vwap_bt["sharpe"]) < 0.50:
        reasons.append(f"vwap_stress_sharpe {vwap_bt['sharpe']:.3f} < 0.50")
    if pbo > 0.45:
        reasons.append(f"cpcv_pbo {pbo:.3f} > 0.45")
    if min_ratio < 0.50:
        reasons.append(f"param_perturbation_min_ratio {min_ratio:.3f} < 0.50")

    report = StrategyQualificationReport(
        strategy_id=strategy.strategy_id,
        name=strategy.name,
        family=strategy.family,
        universe_id=strategy.universe_id,
        granularity=getattr(strategy, "granularity", "1d") or "1d",
        rebalance_cadence=strategy.rebalance_cadence,
        is_start=is_start,
        is_end=is_end,
        prefix_invariance_passed=bool(prefix_ok),
        prefix_max_abs_diff=float(prefix_diff),
        prefix_dates_tested=int(prefix_n),
        buy_fill_rate_pct=float(open_bt["buy_fill_rate_pct"]),
        unbuyable_limit_up_count=int(open_bt["unbuyable_limit_up_count"]),
        unsellable_limit_down_count=int(open_bt["unsellable_limit_down_count"]),
        is_ann_return_pct=float(open_bt["ann_return_pct"]),
        is_benchmark_ann_pct=float(open_bt["benchmark_ann_pct"]),
        is_excess_ann_pct=float(open_bt["excess_ann_pct"]),
        is_sharpe=float(open_bt["sharpe"]),
        is_sortino=float(open_bt["sortino"]),
        is_max_dd_pct=float(open_bt["max_dd_pct"]),
        is_calmar=float(open_bt["calmar"]),
        is_win_rate_pct=float(open_bt["win_rate_pct"]),
        is_turnover_ann=float(open_bt["turnover_ann"]),
        cpcv_pbo=float(pbo),
        dsr=float(dsr),
        vwap_stress_sharpe=float(vwap_bt["sharpe"]),
        param_perturbation_min_ratio=float(min_ratio),
        qualified=not reasons,
        rejection_reasons=reasons,
        math_formula=str(getattr(strategy, "math_derivation", "") or ""),
        indicator_rules=_indicator_rules(strategy),
    )
    detail = {
        "static_findings": findings,
        "prefix_reasons": prefix_reasons,
        "perturbation": perturb_detail,
        "open_backtest": open_bt,
        "vwap_sharpe": float(vwap_bt["sharpe"]),
        "cpcv_pbo": pbo,
        "dsr": dsr,
    }
    return report, detail


def check_portfolio_diversity(returns_by_strategy: dict[str, list[float]]) -> dict[str, Any]:
    """Pairwise return correlations and the equal-weight ensemble risk summary."""
    labels = [key for key, value in returns_by_strategy.items() if value]
    if not labels:
        return {
            "labels": [],
            "correlation": {},
            "max_pairwise_corr": None,
            "mean_pairwise_corr": None,
            "ensemble_sharpe": 0.0,
            "ensemble_ann_return_pct": 0.0,
            "ensemble_max_dd_pct": 0.0,
            "ensemble_calmar": 0.0,
            "n_strategies": 0,
            "n_obs": 0,
        }
    width = min(len(returns_by_strategy[label]) for label in labels)
    matrix = np.vstack([np.asarray(returns_by_strategy[label][:width], dtype=float) for label in labels])
    corr = np.corrcoef(matrix) if labels and width >= 2 else np.eye(len(labels))
    if np.ndim(corr) == 0:
        corr = np.array([[1.0]])
    correlation: dict[str, dict[str, float | None]] = {}
    pair_values: list[float] = []
    for i, left in enumerate(labels):
        correlation[left] = {}
        for j, right in enumerate(labels):
            value = float(corr[i, j]) if corr.shape[0] > i and corr.shape[1] > j else None
            if value is None or not math.isfinite(value):
                correlation[left][right] = None
                continue
            correlation[left][right] = value
            if i < j:
                pair_values.append(value)
    ensemble = np.nanmean(matrix, axis=0)
    ensemble = ensemble[np.isfinite(ensemble)]
    nav = np.cumprod(1.0 + ensemble) if ensemble.size else np.asarray([1.0])
    if nav.size == 0:
        nav = np.asarray([1.0])
    end_nav = float(nav[-1]) if nav.size else 1.0
    ann = _annualized_return_pct(1.0, end_nav, max(ensemble.size, 1))
    max_dd = _max_drawdown_pct(nav)
    return {
        "labels": labels,
        "correlation": correlation,
        "max_pairwise_corr": float(max(pair_values)) if pair_values else None,
        "mean_pairwise_corr": float(np.mean(pair_values)) if pair_values else None,
        "ensemble_sharpe": float(_sharpe(ensemble)),
        "ensemble_ann_return_pct": float(ann),
        "ensemble_max_dd_pct": float(max_dd),
        "ensemble_calmar": float(_calmar(ann, max_dd)),
        "n_strategies": len(labels),
        "n_obs": int(width),
    }


__all__ = [
    "check_portfolio_diversity",
    "compute_cpcv_and_dsr",
    "oos_window_forbidden",
    "qualify_strategy",
    "simulate_is_backtest",
    "static_lookahead_scan",
    "test_parameter_perturbation",
    "verify_prefix_invariance",
]
