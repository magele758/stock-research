"""Causal T+1 paper trading engine for A-shares and ETFs.

Session order on T_k is fixed: dividend continuity, open execution, close mark,
then next-open orders. ``generate_targets`` only ever sees ``trade_date <= signal``.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from quant_core.schemas import (
    PaperDailyNavRecord,
    PaperDailySignalItem,
    PaperOrderRecord,
    PaperPositionRecord,
    PaperStrategySpec,
)
from quant_core.strategies.base import CausalStrategy, TargetAllocation

_ADV_WINDOW = 20
_ADV_PARTICIPATION = 0.05
_LOT = 100


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _iso(value: date | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value[:10]
    return value.isoformat()


def _num(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _positive(value: Any) -> float | None:
    number = _num(value, 0.0)
    return number if number > 0 else None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value) and math.isfinite(float(value))
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y"}


def _lot_floor(shares: float) -> int:
    if shares <= 0:
        return 0
    return int(math.floor(shares / _LOT) * _LOT)


def _fees(asset_type: str) -> tuple[float, float, float, float]:
    """Slippage, commission rate, commission floor, sell stamp rate."""
    if asset_type == "ETF":
        return 0.0005, 0.0001, 0.5, 0.0
    return 0.0008, 0.0002, 5.0, 0.0005


def _commission(notional: float, rate: float, minimum: float) -> float:
    if notional <= 0:
        return 0.0
    return max(minimum, notional * rate)


def _next_session(dates: list[date], day: date) -> date:
    for item in dates:
        if item > day:
            return item
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def _fresh_state(spec: PaperStrategySpec) -> dict[str, Any]:
    capital = float(spec.initial_capital)
    return {
        "cash": capital,
        "prev_nav": capital,
        "peak_nav": capital,
        "bench_level": 1.0,
        "initial_capital": capital,
        "realized_pnl_cum": 0.0,
        "order_seq": 0,
        "buy_target_shares": 0,
        "buy_filled_shares": 0,
        "last_trade_date": None,
        "await_initial": False,
        "positions": {},
        "pending": [],
        "symbols": {},
    }


def ensure_asset_type(bars: pl.DataFrame) -> pl.DataFrame:
    """Guarantee a canonical ``asset_type`` ('ETF' | 'STOCK') column on QuantLake bar frames."""
    if bars.is_empty() or "asset_type" in bars.columns:
        return bars
    conds: list[pl.Expr] = []
    if "board" in bars.columns:
        conds.append(pl.col("board").cast(pl.Utf8).fill_null("").str.to_uppercase().str.starts_with("ETF"))
    if "industry_l1" in bars.columns:
        conds.append(pl.col("industry_l1").cast(pl.Utf8).fill_null("").str.starts_with("ETF_"))
    if "symbol" in bars.columns:
        conds.append(pl.col("symbol").cast(pl.Utf8).fill_null("").str.contains(r"^(51|56|58|15|16)\d{4}\."))
    if not conds:
        return bars.with_columns(pl.lit("STOCK").alias("asset_type"))
    is_etf = conds[0]
    for expr in conds[1:]:
        is_etf = is_etf | expr
    return bars.with_columns(pl.when(is_etf).then(pl.lit("ETF")).otherwise(pl.lit("STOCK")).alias("asset_type"))


def _prepare(bars: pl.DataFrame) -> tuple[pl.DataFrame, dict[tuple[str, date], dict[str, Any]], list[date], dict[str, list[dict[str, Any]]]]:
    frame = ensure_asset_type(bars).with_columns(pl.col("trade_date").cast(pl.Date)).sort(["symbol", "trade_date"])
    index: dict[tuple[str, date], dict[str, Any]] = {}
    hist: dict[str, list[dict[str, Any]]] = {}
    dates: set[date] = set()
    for raw in frame.iter_rows(named=True):
        day = _as_date(raw["trade_date"])
        symbol = str(raw["symbol"])
        row = {
            "symbol": symbol,
            "name": str(raw.get("name") or symbol),
            "trade_date": day,
            "open": _num(raw.get("open")),
            "high": _num(raw.get("high")),
            "low": _num(raw.get("low")),
            "close": _num(raw.get("close")),
            "pre_close": _num(raw.get("pre_close")),
            "volume_shares": _num(raw.get("volume_shares")),
            "amount_ccy": _num(raw.get("amount_ccy")),
            "adj_factor": _num(raw.get("adj_factor"), 1.0) or 1.0,
            "up_limit": _positive(raw.get("up_limit")),
            "down_limit": _positive(raw.get("down_limit")),
            "is_suspended": _truthy(raw.get("is_suspended")),
        }
        index[(symbol, day)] = row
        hist.setdefault(symbol, []).append(row)
        dates.add(day)
    calendar = sorted(dates)
    return frame, index, calendar, hist


def _mean_volume(hist: dict[str, list[dict[str, Any]]], symbol: str, before: date, sessions: int = _ADV_WINDOW) -> float:
    rows = [row for row in hist.get(symbol, []) if row["trade_date"] < before and row["volume_shares"] > 0]
    tail = rows[-sessions:]
    if not tail:
        return 0.0
    return sum(row["volume_shares"] for row in tail) / len(tail)


def _mean_amount(hist: dict[str, list[dict[str, Any]]], symbol: str, as_of: date, sessions: int = _ADV_WINDOW) -> float:
    rows = [row for row in hist.get(symbol, []) if row["trade_date"] <= as_of]
    tail = rows[-sessions:]
    if not tail:
        return 0.0
    return sum(row["amount_ccy"] for row in tail) / len(tail)


def _suspended(bar: dict[str, Any] | None) -> bool:
    if bar is None:
        return True
    return bar["is_suspended"] or bar["volume_shares"] <= 0 or bar["open"] <= 0


def _buyability(bar: dict[str, Any] | None) -> float:
    if bar is None or _suspended(bar):
        return 0.0
    up_limit = bar["up_limit"]
    if up_limit and bar["close"] >= up_limit * 0.998:
        return 0.0
    return 99.0


def _affordable(cash: float, exec_price: float, rate: float, minimum: float) -> int:
    if cash <= 0 or exec_price <= 0:
        return 0
    qty = _lot_floor(cash / (exec_price * (1.0 + rate)))
    while qty >= _LOT:
        notional = qty * exec_price
        if notional + _commission(notional, rate, minimum) <= cash + 1e-6:
            return qty
        qty -= _LOT
    return 0


class PaperTradingEngine:
    def __init__(self, ledger: Any) -> None:
        self.ledger = ledger

    def run_backfill_or_step(
        self,
        strategies: list[tuple[PaperStrategySpec, CausalStrategy]],
        bars_by_universe: dict[str, pl.DataFrame],
        *,
        start_date: date = date(2026, 2, 2),
        end_date: date | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {"as_of_date": None, "strategies": {}}
        for spec, strategy in strategies:
            result = self._run_one(spec, strategy, bars_by_universe.get(spec.universe_id), start_date, end_date, reset)
            summary["strategies"][spec.strategy_id] = result
            last = result.get("last_trade_date")
            if last is not None and (summary["as_of_date"] is None or last > summary["as_of_date"]):
                summary["as_of_date"] = last
        return summary

    def _run_one(
        self,
        spec: PaperStrategySpec,
        strategy: CausalStrategy,
        bars: pl.DataFrame | None,
        start_date: date,
        end_date: date | None,
        reset: bool,
    ) -> dict[str, Any]:
        if reset:
            self.ledger.reset_strategy(spec.strategy_id)
        self.ledger.upsert_strategy(spec)
        if bars is None or bars.is_empty():
            return {"last_trade_date": None, "nav": float(spec.initial_capital), "processed": 0}
        frame, index, calendar, hist = _prepare(bars)
        state = None if reset else self.ledger.load_state(spec.strategy_id)
        if not state:
            state = _fresh_state(spec)
        self._ensure_state(state, spec)
        eff_start = max(start_date, spec.start_date)
        last = _as_date(state["last_trade_date"]) if state.get("last_trade_date") else None
        sim_dates = [
            day
            for day in calendar
            if day >= eff_start and (end_date is None or day <= end_date) and (last is None or day > last)
        ]
        carry: list[PaperDailySignalItem] = []
        if last is None and not state["pending"]:
            prior = [day for day in calendar if day < eff_start]
            if prior and sim_dates:
                carry = self._bootstrap(state, spec, strategy, frame, index, hist, prior[-1], sim_dates[0])
            elif sim_dates:
                state["await_initial"] = True
        for day in sim_dates:
            self._session(state, spec, strategy, frame, index, calendar, hist, day, carry)
            carry = []
        last_out = _as_date(state["last_trade_date"]) if state.get("last_trade_date") else last
        nav = float(state.get("prev_nav") or spec.initial_capital)
        return {"last_trade_date": last_out, "nav": nav, "processed": len(sim_dates)}

    def _ensure_state(self, state: dict[str, Any], spec: PaperStrategySpec) -> None:
        fresh = _fresh_state(spec)
        for key, value in fresh.items():
            state.setdefault(key, value)
        state["positions"] = dict(state.get("positions") or {})
        state["pending"] = list(state.get("pending") or [])
        state["symbols"] = dict(state.get("symbols") or {})

    def _bootstrap(
        self,
        state: dict[str, Any],
        spec: PaperStrategySpec,
        strategy: CausalStrategy,
        frame: pl.DataFrame,
        index: dict[tuple[str, date], dict[str, Any]],
        hist: dict[str, list[dict[str, Any]]],
        signal_date: date,
        exec_date: date,
    ) -> list[PaperDailySignalItem]:
        prefix = frame.filter(pl.col("trade_date") <= signal_date)
        targets = strategy.generate_targets(prefix, signal_date, {})
        nav = float(state["initial_capital"])
        pending, signals = self._orders_from_targets(
            spec,
            targets,
            positions={},
            nav=nav,
            signal_date=signal_date,
            exec_date=exec_date,
            index=index,
            hist=hist,
            force_symbols=None,
        )
        state["pending"] = [item for item in pending if item["side"] == "BUY"]
        return signals

    def _session(
        self,
        state: dict[str, Any],
        spec: PaperStrategySpec,
        strategy: CausalStrategy,
        frame: pl.DataFrame,
        index: dict[tuple[str, date], dict[str, Any]],
        calendar: list[date],
        hist: dict[str, list[dict[str, Any]]],
        day: date,
        carry: list[PaperDailySignalItem],
    ) -> None:
        positions: dict[str, dict[str, Any]] = state["positions"]
        realized_today: dict[str, float] = {}
        start_unreal: dict[str, float] = {}
        start_value: dict[str, float] = {}
        for symbol, pos in positions.items():
            shares = int(pos["shares"])
            prev_close = float(pos.get("prev_close") or 0.0)
            avg_cost = float(pos["avg_cost"])
            start_unreal[symbol] = shares * (prev_close - avg_cost)
            start_value[symbol] = shares * prev_close
        self._apply_corporate_actions(state, positions, index, day, realized_today)
        day_orders = self._execute_pending(state, positions, index, hist, day, realized_today)
        close_px = {symbol: bar["close"] for (symbol, bar_day), bar in index.items() if bar_day == day and bar["close"] > 0}
        market_values: dict[str, float] = {}
        for symbol, pos in list(positions.items()):
            px = close_px.get(symbol, float(pos.get("prev_close") or 0.0))
            market_values[symbol] = int(pos["shares"]) * px
        market_value = sum(market_values.values())
        nav = float(state["cash"]) + market_value
        prev_nav = float(state["prev_nav"])
        initial = float(state["initial_capital"])
        daily_pnl = nav - prev_nav
        daily_return = (daily_pnl / prev_nav * 100.0) if prev_nav else 0.0
        cum_pnl = nav - initial
        cum_return = (cum_pnl / initial * 100.0) if initial else 0.0
        bench_level = self._step_benchmark(state, index, day)
        bench_return = (bench_level - 1.0) * 100.0
        peak = max(float(state["peak_nav"]), nav)
        drawdown = (nav / peak - 1.0) * 100.0 if peak else 0.0
        buy_target = int(state["buy_target_shares"])
        buy_filled = int(state["buy_filled_shares"])
        fill_rate = (buy_filled / buy_target * 100.0) if buy_target else 100.0
        unrealized = 0.0
        pos_records: list[PaperPositionRecord] = []
        for symbol in sorted(positions):
            pos = positions[symbol]
            shares = int(pos["shares"])
            px = close_px.get(symbol, float(pos.get("prev_close") or 0.0))
            avg_cost = float(pos["avg_cost"])
            mv = shares * px
            cost = avg_cost * shares
            end_unreal = mv - cost
            unrealized += end_unreal
            start_u = start_unreal.get(symbol, 0.0)
            pos_daily = (end_unreal - start_u) + realized_today.get(symbol, 0.0)
            base = start_value.get(symbol) or cost
            pos_ret = (pos_daily / base * 100.0) if base else 0.0
            entry = _as_date(pos["entry_date"])
            prev_close = float(pos.get("prev_close") or 0.0)
            if symbol not in start_value:
                bar = index.get((symbol, day))
                prev_close = float(bar["pre_close"]) if bar and bar["pre_close"] > 0 else float(pos.get("prev_close") or px)
            unreal_ret = (end_unreal / cost * 100.0) if cost else 0.0
            pos_records.append(
                PaperPositionRecord(
                    strategy_id=spec.strategy_id,
                    as_of_date=day,
                    symbol=symbol,
                    name=str(pos.get("name") or symbol),
                    asset_type=pos.get("asset_type") or "STOCK",
                    shares=shares,
                    avg_cost=avg_cost,
                    close_price=px,
                    prev_close=prev_close,
                    market_value=mv,
                    weight_pct=(mv / nav * 100.0) if nav else 0.0,
                    daily_pnl=pos_daily,
                    daily_return_pct=pos_ret,
                    unrealized_pnl=end_unreal,
                    unrealized_return_pct=unreal_ret,
                    entry_date=entry,
                    holding_days=(day - entry).days,
                    stop_loss_price=pos.get("stop_loss_price"),
                    take_profit_price=pos.get("take_profit_price"),
                    signal_score=float(pos.get("signal_score") or 0.0),
                )
            )
        filled_n = sum(1 for row in day_orders if row.status == "FILLED")
        rejected_n = sum(1 for row in day_orders if row.status != "FILLED")
        turnover_notional = sum(row.notional for row in day_orders if row.status == "FILLED")
        nav_record = PaperDailyNavRecord(
            strategy_id=spec.strategy_id,
            trade_date=day,
            nav=nav,
            cash=float(state["cash"]),
            market_value=market_value,
            daily_pnl=daily_pnl,
            daily_return_pct=daily_return,
            cum_pnl=cum_pnl,
            cum_return_pct=cum_return,
            benchmark_return_pct=bench_return,
            excess_return_pct=cum_return - bench_return,
            drawdown_pct=drawdown,
            positions_count=len(positions),
            turnover_pct=(turnover_notional / prev_nav * 100.0) if prev_nav else 0.0,
            trades_filled=filled_n,
            trades_rejected=rejected_n,
            buy_fill_rate_pct=fill_rate,
            realized_pnl_cum=float(state["realized_pnl_cum"]),
            unrealized_pnl=unrealized,
        )
        signals = self._plan_next(state, spec, strategy, frame, index, calendar, hist, day, nav, close_px)
        for symbol, pos in positions.items():
            bar = index.get((symbol, day))
            if bar and bar["close"] > 0:
                pos["prev_close"] = bar["close"]
            if bar and bar["adj_factor"] > 0:
                pos["last_adj_factor"] = bar["adj_factor"]
        state["prev_nav"] = nav
        state["peak_nav"] = peak
        state["last_trade_date"] = day.isoformat()
        state["await_initial"] = False
        self.ledger.save_day_snapshot(
            nav=nav_record,
            positions=pos_records,
            orders=day_orders,
            signals=[*carry, *signals],
            state=state,
        )

    def _apply_corporate_actions(
        self,
        state: dict[str, Any],
        positions: dict[str, dict[str, Any]],
        index: dict[tuple[str, date], dict[str, Any]],
        day: date,
        realized_today: dict[str, float],
    ) -> None:
        for symbol, pos in positions.items():
            bar = index.get((symbol, day))
            if bar is None:
                continue
            last_adj = float(pos.get("last_adj_factor") or 0.0)
            adj = float(bar["adj_factor"] or 0.0)
            if last_adj <= 0 or adj <= 0:
                continue
            ratio = adj / last_adj
            if ratio <= 1.0001:
                continue
            shares = int(pos["shares"])
            prev_close = float(pos.get("prev_close") or 0.0)
            if shares <= 0 or prev_close <= 0:
                continue
            dividend = shares * (prev_close - prev_close / ratio)
            state["cash"] = float(state["cash"]) + dividend
            state["realized_pnl_cum"] = float(state["realized_pnl_cum"]) + dividend
            book = self._symbol_book(state, symbol, str(pos.get("name") or symbol), str(pos.get("asset_type") or "STOCK"))
            book["realized"] = float(book.get("realized") or 0.0) + dividend
            realized_today[symbol] = realized_today.get(symbol, 0.0) + dividend
            if pos.get("stop_loss_price") is not None:
                pos["stop_loss_price"] = float(pos["stop_loss_price"]) / ratio
            if pos.get("take_profit_price") is not None:
                pos["take_profit_price"] = float(pos["take_profit_price"]) / ratio

    def _execute_pending(
        self,
        state: dict[str, Any],
        positions: dict[str, dict[str, Any]],
        index: dict[tuple[str, date], dict[str, Any]],
        hist: dict[str, list[dict[str, Any]]],
        day: date,
        realized_today: dict[str, float],
    ) -> list[PaperOrderRecord]:
        pending = list(state.get("pending") or [])
        sells = sorted((row for row in pending if row["side"] == "SELL"), key=lambda row: row["symbol"])
        buys = sorted((row for row in pending if row["side"] == "BUY"), key=lambda row: (-float(row.get("score") or 0.0), row["symbol"]))
        kept: list[dict[str, Any]] = []
        records: list[PaperOrderRecord] = []
        for order in sells:
            record, keep = self._exec_sell(state, positions, index, day, order, realized_today)
            records.append(record)
            if keep:
                kept.append(order)
        for order in buys:
            record = self._exec_buy(state, positions, index, hist, day, order)
            records.append(record)
        state["pending"] = kept
        return records

    def _next_order_id(self, state: dict[str, Any], strategy_id: str, signal_date: date, exec_date: date, side: str, symbol: str) -> str:
        state["order_seq"] = int(state.get("order_seq") or 0) + 1
        return f"po-{strategy_id}-{signal_date:%Y%m%d}-{exec_date:%Y%m%d}-{side}-{symbol}-{state['order_seq']}"

    def _exec_sell(
        self,
        state: dict[str, Any],
        positions: dict[str, dict[str, Any]],
        index: dict[tuple[str, date], dict[str, Any]],
        day: date,
        order: dict[str, Any],
        realized_today: dict[str, float],
    ) -> tuple[PaperOrderRecord, bool]:
        symbol = order["symbol"]
        pos = positions.get(symbol)
        bar = index.get((symbol, day))
        target = int(order["target_shares"])
        signal_date = _as_date(order["signal_date"])
        asset = order.get("asset_type") or "STOCK"
        status = "FILLED"
        reason = "filled"
        keep = False
        filled = 0
        exec_price = None
        notional = commission = stamp = slip_cost = realized = 0.0
        if pos is None or int(pos["shares"]) <= 0:
            status, reason, keep = "REJECTED_LIQUIDITY", "no_position", False
        else:
            entry = _as_date(pos["entry_date"])
            if entry >= day:
                status, reason, keep = "SKIPPED_T1", "t1_locked", False
            elif _suspended(bar):
                status, reason, keep = "REJECTED_SUSPENDED", "suspended", True
            else:
                assert bar is not None
                down = bar["down_limit"]
                if down and bar["open"] <= down * 1.002 and bar["high"] <= down * 1.002:
                    status, reason, keep = "DEFERRED_LIMIT_DOWN", "limit_down", True
                else:
                    filled = min(int(pos["shares"]), target)
                    slip, rate, minimum, stamp_rate = _fees(asset)
                    exec_price = bar["open"] * (1.0 - slip)
                    notional = filled * exec_price
                    commission = _commission(notional, rate, minimum)
                    stamp = notional * stamp_rate
                    slip_cost = filled * bar["open"] * slip
                    proceeds = notional - commission - stamp
                    realized = proceeds - float(pos["avg_cost"]) * filled
                    state["cash"] = float(state["cash"]) + proceeds
                    state["realized_pnl_cum"] = float(state["realized_pnl_cum"]) + realized
                    book = self._symbol_book(state, symbol, str(pos.get("name") or symbol), asset)
                    book["realized"] = float(book.get("realized") or 0.0) + realized
                    realized_today[symbol] = realized_today.get(symbol, 0.0) + realized
                    left = int(pos["shares"]) - filled
                    if left <= 0:
                        positions.pop(symbol, None)
                    else:
                        pos["shares"] = left
        record = self._order_record(
            state,
            order,
            day,
            signal_date,
            status,
            reason,
            filled,
            exec_price,
            notional,
            commission,
            stamp,
            slip_cost,
            realized,
        )
        return record, keep

    def _exec_buy(
        self,
        state: dict[str, Any],
        positions: dict[str, dict[str, Any]],
        index: dict[tuple[str, date], dict[str, Any]],
        hist: dict[str, list[dict[str, Any]]],
        day: date,
        order: dict[str, Any],
    ) -> PaperOrderRecord:
        symbol = order["symbol"]
        bar = index.get((symbol, day))
        signal_date = _as_date(order["signal_date"])
        asset = order.get("asset_type") or "STOCK"
        target = int(order["target_shares"])
        state["buy_target_shares"] = int(state.get("buy_target_shares") or 0) + target
        status = "FILLED"
        reason = "filled"
        filled = 0
        exec_price = None
        notional = commission = slip_cost = 0.0
        if _suspended(bar):
            status, reason = "REJECTED_SUSPENDED", "suspended"
        else:
            assert bar is not None
            up_limit = bar["up_limit"]
            sealed = bar["high"] == bar["low"] and up_limit is not None and bar["close"] >= up_limit * 0.998
            if up_limit and (bar["open"] >= up_limit * 0.998 or sealed):
                status, reason = "REJECTED_LIMIT_UP", "limit_up"
            else:
                guard = order.get("limit_guard_price")
                if guard is not None and bar["open"] > float(guard):
                    status, reason = "REJECTED_LIMIT_GUARD", "limit_guard"
                else:
                    adv = _mean_volume(hist, symbol, day)
                    cap = _lot_floor(_ADV_PARTICIPATION * adv)
                    slip, rate, minimum, _stamp = _fees(asset)
                    exec_price = bar["open"] * (1.0 + slip)
                    qty = min(_lot_floor(target), cap)
                    qty = min(qty, _affordable(float(state["cash"]), exec_price, rate, minimum))
                    if qty < _LOT:
                        status, reason, exec_price = "REJECTED_LIQUIDITY", "liquidity", None
                    else:
                        filled = qty
                        notional = filled * exec_price
                        commission = _commission(notional, rate, minimum)
                        slip_cost = filled * bar["open"] * slip
                        state["cash"] = float(state["cash"]) - notional - commission
                        self._apply_fill(state, positions, order, bar, day, filled, notional, commission)
        if filled:
            state["buy_filled_shares"] = int(state.get("buy_filled_shares") or 0) + filled
        return self._order_record(
            state,
            order,
            day,
            signal_date,
            status,
            reason,
            filled,
            exec_price,
            notional,
            commission,
            0.0,
            slip_cost,
            0.0,
        )

    def _apply_fill(
        self,
        state: dict[str, Any],
        positions: dict[str, dict[str, Any]],
        order: dict[str, Any],
        bar: dict[str, Any],
        day: date,
        filled: int,
        notional: float,
        commission: float,
    ) -> None:
        symbol = order["symbol"]
        asset = order.get("asset_type") or "STOCK"
        name = str(order.get("name") or bar["name"])
        cost = notional + commission
        book = self._symbol_book(state, symbol, name, asset)
        book["cost_basis"] = float(book.get("cost_basis") or 0.0) + cost
        pos = positions.get(symbol)
        stop_pct = order.get("stop_loss_pct")
        take_pct = order.get("take_profit_pct")
        if pos is None:
            avg = cost / filled
            positions[symbol] = {
                "name": name,
                "asset_type": asset,
                "shares": filled,
                "avg_cost": avg,
                "entry_date": day.isoformat(),
                "last_adj_factor": bar["adj_factor"],
                "prev_close": bar["pre_close"] if bar["pre_close"] > 0 else bar["open"],
                "stop_loss_price": None if stop_pct is None else avg * (1.0 - float(stop_pct)),
                "take_profit_price": None if take_pct is None else avg * (1.0 + float(take_pct)),
                "signal_score": float(order.get("score") or 0.0),
            }
            return
        shares = int(pos["shares"]) + filled
        avg = (float(pos["avg_cost"]) * int(pos["shares"]) + cost) / shares
        pos["shares"] = shares
        pos["avg_cost"] = avg
        pos["name"] = name
        pos["asset_type"] = asset
        pos["signal_score"] = float(order.get("score") or pos.get("signal_score") or 0.0)
        if stop_pct is not None:
            pos["stop_loss_price"] = avg * (1.0 - float(stop_pct))
        if take_pct is not None:
            pos["take_profit_price"] = avg * (1.0 + float(take_pct))
        if not pos.get("entry_date"):
            pos["entry_date"] = day.isoformat()

    def _symbol_book(self, state: dict[str, Any], symbol: str, name: str, asset_type: str) -> dict[str, Any]:
        book = state["symbols"].get(symbol)
        if book is None:
            book = {"name": name, "asset_type": asset_type, "realized": 0.0, "cost_basis": 0.0}
            state["symbols"][symbol] = book
        else:
            book.setdefault("name", name)
            book.setdefault("asset_type", asset_type)
            book.setdefault("realized", 0.0)
            book.setdefault("cost_basis", 0.0)
        return book

    def _order_record(
        self,
        state: dict[str, Any],
        order: dict[str, Any],
        day: date,
        signal_date: date,
        status: str,
        reason: str,
        filled: int,
        exec_price: float | None,
        notional: float,
        commission: float,
        stamp: float,
        slip_cost: float,
        realized: float,
    ) -> PaperOrderRecord:
        indicators = {str(key): float(value) for key, value in (order.get("indicators") or {}).items()}
        return PaperOrderRecord(
            order_id=self._next_order_id(state, order.get("strategy_id") or "", signal_date, day, order["side"], order["symbol"]),
            strategy_id=order.get("strategy_id") or "",
            signal_date=signal_date,
            exec_date=day,
            symbol=order["symbol"],
            name=str(order.get("name") or order["symbol"]),
            asset_type=order.get("asset_type") or "STOCK",
            side=order["side"],
            target_shares=int(order["target_shares"]),
            filled_shares=int(filled),
            ref_close=float(order.get("ref_close") or 0.0),
            limit_guard_price=None if order.get("limit_guard_price") is None else float(order["limit_guard_price"]),
            exec_price=exec_price,
            notional=notional,
            commission=commission,
            stamp_duty=stamp,
            slippage_cost=slip_cost,
            total_cost=commission + stamp + slip_cost,
            realized_pnl=realized,
            status=status,  # type: ignore[arg-type]
            reason=reason,
            indicators=indicators,
        )

    def _step_benchmark(self, state: dict[str, Any], index: dict[tuple[str, date], dict[str, Any]], day: date) -> float:
        returns = []
        for symbol, bar_day in sorted(index):
            if bar_day != day:
                continue
            bar = index[(symbol, bar_day)]
            if bar["pre_close"] > 0 and bar["close"] > 0:
                returns.append(bar["close"] / bar["pre_close"] - 1.0)
        day_ret = sum(returns) / len(returns) if returns else 0.0
        level = float(state.get("bench_level") or 1.0) * (1.0 + day_ret)
        state["bench_level"] = level
        return level

    def _plan_next(
        self,
        state: dict[str, Any],
        spec: PaperStrategySpec,
        strategy: CausalStrategy,
        frame: pl.DataFrame,
        index: dict[tuple[str, date], dict[str, Any]],
        calendar: list[date],
        hist: dict[str, list[dict[str, Any]]],
        day: date,
        nav: float,
        close_px: dict[str, float],
    ) -> list[PaperDailySignalItem]:
        positions: dict[str, dict[str, Any]] = state["positions"]
        forced: set[str] = set()
        for symbol, pos in positions.items():
            px = close_px.get(symbol)
            if px is None:
                continue
            stop = pos.get("stop_loss_price")
            take = pos.get("take_profit_price")
            if (stop is not None and px <= float(stop)) or (take is not None and px >= float(take)):
                forced.add(symbol)
        idx = calendar.index(day)
        initial = bool(state.get("await_initial"))
        do_rebalance = initial or bool(strategy.should_rebalance(calendar, idx))
        weights = {}
        if nav > 0:
            for symbol, pos in positions.items():
                px = close_px.get(symbol, 0.0)
                weights[symbol] = int(pos["shares"]) * px / nav
        targets: list[TargetAllocation] = []
        if do_rebalance:
            prefix = frame.filter(pl.col("trade_date") <= day)
            targets = list(strategy.generate_targets(prefix, day, weights))
        target_map = {item.symbol: item for item in targets}
        desired: dict[str, int] = {}
        if do_rebalance:
            symbols = set(positions) | set(target_map)
            for symbol in symbols:
                target = target_map.get(symbol)
                weight = max(0.0, float(target.target_weight)) if target is not None else 0.0
                px = close_px.get(symbol, 0.0)
                if weight <= 0 or px <= 0:
                    desired[symbol] = 0
                else:
                    desired[symbol] = _lot_floor(weight * nav / px)
        for symbol in forced:
            desired[symbol] = 0
        exec_date = _next_session(calendar, day)
        new_orders: list[dict[str, Any]] = []
        signals: list[PaperDailySignalItem] = []
        signaled: set[str] = set()
        for symbol in sorted(desired):
            have = int(positions[symbol]["shares"]) if symbol in positions else 0
            want = int(desired[symbol])
            if want > have:
                delta = _lot_floor(want - have)
                action = "BUY" if delta >= _LOT else "HOLD"
                qty = delta if action == "BUY" else 0
            elif want < have:
                action = "SELL"
                qty = have - want
            else:
                action = "HOLD"
                qty = 0
            if action in {"BUY", "SELL"} and qty > 0:
                new_orders.append(self._pending_order(spec, target_map.get(symbol), positions.get(symbol), index, day, symbol, action, qty))
            signals.append(
                self._signal(
                    spec,
                    target_map.get(symbol),
                    positions.get(symbol),
                    index,
                    hist,
                    day,
                    exec_date,
                    symbol,
                    action,
                    nav,
                    close_px,
                    want,
                )
            )
            signaled.add(symbol)
        if not do_rebalance:
            for symbol in sorted(positions):
                if symbol in signaled:
                    continue
                signals.append(
                    self._signal(
                        spec,
                        None,
                        positions[symbol],
                        index,
                        hist,
                        day,
                        exec_date,
                        symbol,
                        "HOLD",
                        nav,
                        close_px,
                        int(positions[symbol]["shares"]),
                    )
                )
        self._merge_pending(state, new_orders)
        signals.sort(key=lambda item: (item.symbol, item.action))
        return signals

    def _orders_from_targets(
        self,
        spec: PaperStrategySpec,
        targets: list[TargetAllocation],
        positions: dict[str, dict[str, Any]],
        nav: float,
        signal_date: date,
        exec_date: date,
        index: dict[tuple[str, date], dict[str, Any]],
        hist: dict[str, list[dict[str, Any]]],
        force_symbols: set[str] | None,
    ) -> tuple[list[dict[str, Any]], list[PaperDailySignalItem]]:
        pending: list[dict[str, Any]] = []
        signals: list[PaperDailySignalItem] = []
        close_px = {}
        for target in targets:
            bar = index.get((target.symbol, signal_date))
            if bar and bar["close"] > 0:
                close_px[target.symbol] = bar["close"]
        for target in sorted(targets, key=lambda item: item.symbol):
            px = close_px.get(target.symbol, 0.0)
            want = _lot_floor(target.target_weight * nav / px) if px > 0 and target.target_weight > 0 else 0
            have = int(positions.get(target.symbol, {}).get("shares") or 0)
            if want > have and _lot_floor(want - have) >= _LOT:
                qty = _lot_floor(want - have)
                pending.append(self._pending_order(spec, target, positions.get(target.symbol), index, signal_date, target.symbol, "BUY", qty))
                action = "BUY"
            else:
                action = "HOLD"
                qty = 0
            signals.append(
                self._signal(spec, target, positions.get(target.symbol), index, hist, signal_date, exec_date, target.symbol, action, nav, close_px, want if action == "BUY" else have)
            )
            if qty == 0 and action == "BUY":
                action = "HOLD"
        signals.sort(key=lambda item: (item.symbol, item.action))
        return pending, signals

    def _pending_order(
        self,
        spec: PaperStrategySpec,
        target: TargetAllocation | None,
        pos: dict[str, Any] | None,
        index: dict[tuple[str, date], dict[str, Any]],
        signal_date: date,
        symbol: str,
        side: str,
        qty: int,
    ) -> dict[str, Any]:
        bar = index.get((symbol, signal_date))
        ref = float(bar["close"]) if bar and bar["close"] > 0 else float((pos or {}).get("prev_close") or 0.0)
        guard_pct = float(target.limit_guard_pct) if target is not None else 0.025
        name = str((pos or {}).get("name") or (bar or {}).get("name") or symbol)
        asset = (target.asset_type if target is not None else None) or (pos or {}).get("asset_type") or "STOCK"
        return {
            "strategy_id": spec.strategy_id,
            "signal_date": signal_date.isoformat(),
            "symbol": symbol,
            "name": name,
            "asset_type": asset,
            "side": side,
            "target_shares": int(qty),
            "limit_guard_price": ref * (1.0 + guard_pct) if ref > 0 else None,
            "ref_close": ref,
            "score": float(target.score) if target is not None else float((pos or {}).get("signal_score") or 0.0),
            "stop_loss_pct": None if target is None else target.stop_loss_pct,
            "take_profit_pct": None if target is None else target.take_profit_pct,
            "indicators": {} if target is None else {str(k): float(v) for k, v in target.indicators.items()},
            "rationale": "" if target is None else target.rationale,
        }

    def _merge_pending(self, state: dict[str, Any], new_orders: list[dict[str, Any]]) -> None:
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for order in state.get("pending") or []:
            merged[(order["symbol"], order["side"])] = order
        for order in new_orders:
            key = (order["symbol"], order["side"])
            if order["side"] == "BUY" and (order["symbol"], "SELL") in merged:
                continue
            existing = merged.get(key)
            if existing is not None and order["side"] == "SELL":
                if int(order["target_shares"]) > int(existing["target_shares"]):
                    existing["target_shares"] = int(order["target_shares"])
                continue
            merged[key] = order
        state["pending"] = [merged[key] for key in sorted(merged)]

    def _signal(
        self,
        spec: PaperStrategySpec,
        target: TargetAllocation | None,
        pos: dict[str, Any] | None,
        index: dict[tuple[str, date], dict[str, Any]],
        hist: dict[str, list[dict[str, Any]]],
        signal_date: date,
        exec_date: date,
        symbol: str,
        action: str,
        nav: float,
        close_px: dict[str, float],
        want_shares: int,
    ) -> PaperDailySignalItem:
        bar = index.get((symbol, signal_date))
        ref = close_px.get(symbol) or (float(bar["close"]) if bar else 0.0)
        guard_pct = float(target.limit_guard_pct) if target is not None else 0.025
        asset = (target.asset_type if target is not None else None) or (pos or {}).get("asset_type") or "STOCK"
        name = str((pos or {}).get("name") or (bar or {}).get("name") or symbol)
        current_mv = 0.0
        if pos is not None and ref > 0:
            current_mv = int(pos["shares"]) * ref
        if target is not None and action == "BUY":
            target_weight = float(target.target_weight) * 100.0
        elif action == "SELL":
            target_weight = (want_shares * ref / nav * 100.0) if nav and ref else 0.0
        elif target is not None:
            target_weight = float(target.target_weight) * 100.0
        else:
            target_weight = (current_mv / nav * 100.0) if nav else 0.0
        stop_px = None
        take_px = None
        if target is not None and target.stop_loss_pct is not None and ref > 0:
            stop_px = ref * (1.0 - float(target.stop_loss_pct))
        elif pos is not None and pos.get("stop_loss_price") is not None:
            stop_px = float(pos["stop_loss_price"])
        if target is not None and target.take_profit_pct is not None and ref > 0:
            take_px = ref * (1.0 + float(target.take_profit_pct))
        elif pos is not None and pos.get("take_profit_price") is not None:
            take_px = float(pos["take_profit_price"])
        indicators = {} if target is None else {str(k): float(v) for k, v in target.indicators.items()}
        return PaperDailySignalItem(
            strategy_id=spec.strategy_id,
            strategy_name=spec.name,
            signal_date=signal_date,
            expected_exec_date=exec_date,
            symbol=symbol,
            name=name,
            asset_type=asset,  # type: ignore[arg-type]
            action=action,  # type: ignore[arg-type]
            target_weight_pct=target_weight,
            current_weight_pct=(current_mv / nav * 100.0) if nav else 0.0,
            ref_close=ref,
            limit_guard_price=ref * (1.0 + guard_pct) if ref > 0 else None,
            stop_loss_price=stop_px,
            take_profit_price=take_px,
            expected_buyability_pct=_buyability(bar),
            adv_20d_mn=_mean_amount(hist, symbol, signal_date),
            score=float(target.score) if target is not None else float((pos or {}).get("signal_score") or 0.0),
            indicator_readings=indicators,
            rationale="" if target is None else target.rationale,
        )
