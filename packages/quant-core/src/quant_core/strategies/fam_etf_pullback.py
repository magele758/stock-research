"""Trend-aligned pullback on liquid A-share ETFs.

Signal at close t, execution at t+1 open. Every indicator uses adjusted
prices ``P = close * adj_factor``. The instance cache only appends bars
with ``trade_date`` greater than the last ingested session, so a later
row cannot revise an earlier feature. Holdings are read from
``current_weights`` on each call; nothing about the book is stored on
``self``.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_RSI_NS = (2, 3, 4, 5, 6, 7, 8)
_NON_BOND = frozenset(
    {"ETF_BROAD", "ETF_SECTOR", "ETF_COMMODITY", "ETF_CROSS_BORDER", "ETF_DIVIDEND"}
)
_UNIVERSES = {
    "non_bond": _NON_BOND,
    "broad_sector": frozenset({"ETF_BROAD", "ETF_SECTOR"}),
    "broad": frozenset({"ETF_BROAD"}),
}
_INVESTED = 0.95
_HELD = 0.02
_BOND_KEEP = 0.75


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


class _Series:
    """Append-only adjusted path for one symbol. Index i is a past bar."""

    __slots__ = (
        "industry",
        "dates",
        "pos",
        "px",
        "ps",
        "vol_ps",
        "amt_ps",
        "tr_ps",
        "suspended",
        "rsi",
        "_avg_g",
        "_avg_l",
    )

    def __init__(self) -> None:
        self.industry = ""
        self.dates: list[date] = []
        self.pos: dict[date, int] = {}
        self.px: list[float] = []
        self.ps: list[float] = [0.0]
        self.vol_ps: list[float] = [0.0]
        self.amt_ps: list[float] = [0.0]
        self.tr_ps: list[float] = [0.0]
        self.suspended: list[bool] = []
        self.rsi: dict[int, list[float]] = {n: [] for n in _RSI_NS}
        self._avg_g: dict[int, float | None] = {n: None for n in _RSI_NS}
        self._avg_l: dict[int, float | None] = {n: None for n in _RSI_NS}

    def add(
        self,
        session: date,
        px: float,
        hi: float,
        lo: float,
        volume: float,
        amount: float,
        industry: str,
        suspended: bool,
    ) -> None:
        if session in self.pos:
            return
        i = len(self.px)
        prev = self.px[-1] if i else px
        tr = hi - lo
        if i:
            tr = max(tr, abs(hi - prev), abs(lo - prev))
        if tr < 0.0:
            tr = 0.0
        self.px.append(px)
        self.ps.append(self.ps[-1] + px)
        self.vol_ps.append(self.vol_ps[-1] + max(volume, 0.0))
        self.amt_ps.append(self.amt_ps[-1] + max(amount, 0.0))
        self.tr_ps.append(self.tr_ps[-1] + tr)
        self.suspended.append(bool(suspended))
        self.dates.append(session)
        self.pos[session] = i
        if industry:
            self.industry = industry
        gain = max(px - prev, 0.0) if i else 0.0
        loss = max(prev - px, 0.0) if i else 0.0
        for n in _RSI_NS:
            if i == 0:
                self.rsi[n].append(50.0)
                continue
            alpha = 1.0 / n
            avg_g = self._avg_g[n]
            avg_l = self._avg_l[n]
            if avg_g is None or avg_l is None:
                avg_g, avg_l = gain, loss
            else:
                avg_g = avg_g + alpha * (gain - avg_g)
                avg_l = avg_l + alpha * (loss - avg_l)
            self._avg_g[n] = avg_g
            self._avg_l[n] = avg_l
            if avg_l <= 1e-12 and avg_g <= 1e-12:
                value = 50.0
            elif avg_l <= 1e-12:
                value = 100.0
            else:
                rs = avg_g / avg_l
                value = 100.0 - 100.0 / (1.0 + rs)
            self.rsi[n].append(value)

    def mean(self, prefix: list[float], i: int, window: int) -> float | None:
        if window <= 0 or i + 1 < window:
            return None
        return (prefix[i + 1] - prefix[i + 1 - window]) / window

    def ret(self, i: int, lag: int) -> float | None:
        if lag <= 0 or i < lag:
            return None
        base = self.px[i - lag]
        if base <= 0.0:
            return None
        return self.px[i] / base - 1.0


class EtfTrendPullbackStrategy(CausalStrategy):
    """Buy a short dip inside a confirmed medium-term ETF uptrend.

    Idle weight sits in the most liquid ``ETF_BOND`` name. New equity
    slots open only on the pullback trigger; a name already held is kept
    until the rebound, the trend break, or the simulator stop / target.
    """

    strategy_id = "strat_03_etf_pullback"
    name = "ETF Trend Pullback"
    family = "etf_pullback"
    description = (
        "Broad A-share equity ETFs: buy a 3-session dip inside a positive "
        "60-session trend, hold until that trend breaks, and park unused "
        "weight in the most liquid bond ETF."
    )
    universe_id = "CN_ETF"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "1D"
    indicator_summary = "\n".join(
        [
            "Buy: industry is ETF_BROAD, not suspended, 20-session average amount >= 50e6 CNY, P > MA_60, 60-session return > 0, 3-session return inside [-7%, -2%], and vol_3/vol_20 <= 1.",
            "P = close * adj_factor. MA, return, and volume averages all use that adjusted path.",
            "Hold the name until the trend filter fails: P <= MA_60 or the 60-session return <= 0. A same-day exit cannot re-enter.",
            "Attach a 7% stop to the equity fill. The simulator evaluates it from the fill price.",
            "Two equal slots share a 90% equity budget. Residual weight, up to a 95% gross cap, parks in the highest 20-session amount ETF_BOND. A held bond stays if its amount is at least 75% of the leader.",
            "Signal at the close. The order fills on the next open. limit_guard_pct is 0.18 so an ordinary post-dip gap still fills; the exchange limit-up check still blocks a one-price limit-up.",
        ]
    )
    execution_rules = (
        "Rebalance every session so pullback entries and exits are not delayed. "
        "Orders fill on the next open. limit_guard_pct stays wide because the "
        "edge is the post-dip open, while the exchange limit-up check still "
        "blocks one-price limit-up buys. Stop-loss and take-profit arm on the equity fill."
    )
    math_derivation = (
        "P_t = C_t * A_t. MA_n(t) = mean(P_{t-n+1..t}). "
        "R_k(t) = P_t / P_{t-k} - 1. "
        "VolRatio_t = mean(V, 3) / mean(V, 20). "
        "Trend_t = 1{P_t > MA_60(t) and R_60(t) > 0}. "
        "Entry_t = Trend_t and 1{R_3(t) in [-0.07, -0.02]} and 1{VolRatio_t <= 1} "
        "and 1{industry = ETF_BROAD} and 1{amount_20 >= 5e7} and 1{not suspended}. "
        "Exit when Trend_t = 0, or when the fill is down 7%. "
        "Slot weight = 0.90 / 2. Bond weight = max(0.95 - slot * n_open, 0). "
        "Signal at close t, fill at open t+1."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._books: dict[str, _Series] = {}
        self._by_date: dict[date, list[str]] = {}
        self._last_date: date | None = None

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "signal_mode": "drawdown",
            "exit_mode": "ride",
            "trend_mode": "px_ret",
            "universe_mode": "broad",
            "ma_trend": 60,
            "ret_lookback": 3,
            "ret_low": -0.07,
            "ret_high": -0.02,
            "vol_ratio_max": 1.0,
            "min_amount": 50_000_000.0,
            "max_positions": 2,
            "equity_weight": 0.90,
            "stop_loss_pct": 0.07,
            "limit_guard_pct": 0.18,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        step = int(self.params.get("rebalance_every_n_days", 1))
        return idx % max(step, 1) == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        session = _as_date(as_of_date)
        if self._last_date is None or session > self._last_date:
            self._ingest(hist)
        weights = current_weights or {}
        return self._allocate(session, weights)

    def _ingest(self, hist: pl.DataFrame) -> None:
        if hist.is_empty():
            return
        frame = hist
        if self._last_date is not None:
            frame = hist.filter(pl.col("trade_date") > self._last_date)
            if frame.is_empty():
                return
        volume_name = "volume" if "volume" in frame.columns else "volume_shares"
        columns = [
            "trade_date",
            "symbol",
            "close",
            "high",
            "low",
            "adj_factor",
            volume_name,
            "amount_ccy",
            "industry_l1",
            "is_suspended",
        ]
        present = [name for name in columns if name in frame.columns]
        view = frame.select(present).sort(["trade_date", "symbol"])
        newest: date | None = self._last_date
        for row in view.iter_rows(named=True):
            session = _as_date(row["trade_date"])
            symbol = str(row.get("symbol") or "")
            close = _num(row.get("close"))
            factor = _num(row.get("adj_factor"), 1.0)
            if not symbol or close <= 0.0 or factor <= 0.0:
                continue
            high = _num(row.get("high"), close)
            low = _num(row.get("low"), close)
            if high <= 0.0:
                high = close
            if low <= 0.0:
                low = close
            book = self._books.get(symbol)
            if book is None:
                book = _Series()
                self._books[symbol] = book
            book.add(
                session,
                close * factor,
                high * factor,
                low * factor,
                _num(row.get(volume_name)),
                _num(row.get("amount_ccy")),
                str(row.get("industry_l1") or ""),
                bool(row.get("is_suspended")),
            )
            names = self._by_date.get(session)
            if names is None:
                self._by_date[session] = [symbol]
            elif symbol not in names:
                names.append(symbol)
            if newest is None or session > newest:
                newest = session
        self._last_date = newest

    def _allocate(self, session: date, weights: dict[str, float]) -> list[TargetAllocation]:
        names = self._by_date.get(session)
        if not names:
            return []
        p = self.params
        rsi_n = _clamp_int(p.get("rsi_n", 4), 2, 8)
        rsi_entry = float(p.get("rsi_entry", 30))
        rsi_exit = float(p.get("rsi_exit", 58))
        ma_trend = max(int(p.get("ma_trend", 60)), 2)
        ma_fast = max(int(p.get("ma_fast", 5)), 2)
        ret_lookback = max(int(p.get("ret_lookback", 3)), 1)
        ret_low = float(p.get("ret_low", -0.07))
        ret_high = float(p.get("ret_high", -0.02))
        if ret_low > ret_high:
            ret_low, ret_high = ret_high, ret_low
        vol_max = float(p.get("vol_ratio_max", 1.0))
        z_entry = float(p.get("z_entry", -1.0))
        min_amount = float(p.get("min_amount", 50_000_000.0))
        slots = max(int(p.get("max_positions", 3)), 1)
        equity_weight = min(max(float(p.get("equity_weight", 0.60)), 0.0), _INVESTED)
        stop = float(p.get("stop_loss_pct", 0.06))
        take = float(p.get("take_profit_pct", 0.045))
        guard = float(p.get("limit_guard_pct", 0.18))
        signal_mode = str(p.get("signal_mode", "drawdown"))
        exit_mode = str(p.get("exit_mode", "rebound"))
        trend_mode = str(p.get("trend_mode", "px_ret"))
        allowed = _UNIVERSES.get(str(p.get("universe_mode", "non_bond")), _NON_BOND)
        use_take = exit_mode == "rebound" and take > 0.0
        slot_w = equity_weight / slots

        views: dict[str, dict[str, float | str | bool | None]] = {}
        for symbol in names:
            view = self._view(
                symbol,
                session,
                rsi_n=rsi_n,
                ma_trend=ma_trend,
                ma_fast=ma_fast,
                ret_lookback=ret_lookback,
            )
            if view is not None:
                views[symbol] = view

        def trend_ok(view: dict[str, Any]) -> bool:
            px = float(view["px"])
            ma_s = view["ma_trend"]
            ret60 = view["ret60"]
            if ma_s is None or px <= float(ma_s):
                return False
            if ret60 is None or float(ret60) <= 0.0:
                return False
            if trend_mode == "stack":
                ma20 = view["ma20"]
                return ma20 is not None and float(ma20) > float(ma_s)
            return True

        def pullback_ok(view: dict[str, Any]) -> bool:
            rsi = view["rsi"]
            ret_k = view["ret_k"]
            vol_ratio = view["vol_ratio"]
            zed = view["z"]
            rsi_hit = rsi is not None and float(rsi) <= rsi_entry
            dd_hit = ret_k is not None and ret_low <= float(ret_k) <= ret_high
            z_hit = zed is not None and float(zed) <= z_entry
            if signal_mode == "rsi":
                triggered = rsi_hit
            elif signal_mode == "drawdown":
                triggered = dd_hit
            elif signal_mode == "zscore":
                triggered = z_hit
            elif signal_mode == "rsi_drawdown":
                triggered = rsi_hit and dd_hit
            else:
                triggered = rsi_hit or dd_hit
            if not triggered:
                return False
            if vol_ratio is None or float(vol_ratio) > vol_max:
                return False
            return True

        def liquid_equity(view: dict[str, Any]) -> bool:
            industry = str(view["industry"])
            amt20 = view["amt20"]
            if industry not in allowed:
                return False
            if view["suspended"]:
                return False
            if amt20 is None or float(amt20) < min_amount:
                return False
            return True

        def rebound(view: dict[str, Any]) -> bool:
            rsi = view["rsi"]
            ma_f = view["ma_fast"]
            px = float(view["px"])
            rsi_hit = rsi is not None and float(rsi) >= rsi_exit
            ma_hit = ma_f is not None and px > float(ma_f)
            if exit_mode == "rsi":
                return rsi_hit
            if exit_mode == "ma":
                return ma_hit
            return rsi_hit or ma_hit

        def trend_broken(view: dict[str, Any]) -> bool:
            return not trend_ok(view)

        def score_of(view: dict[str, Any]) -> float:
            rsi = view["rsi"]
            ret_k = view["ret_k"]
            zed = view["z"]
            amt20 = float(view["amt20"] or 0.0)
            liquidity = 0.0 if amt20 <= 0.0 else math.log10(amt20)
            if signal_mode == "drawdown":
                primary = 0.0 if ret_k is None else -float(ret_k)
            elif signal_mode == "zscore":
                primary = 0.0 if zed is None else -float(zed)
            else:
                primary = 0.0 if rsi is None else (100.0 - float(rsi))
            return primary * 100.0 + liquidity

        held_equity: list[str] = []
        held_bond: str | None = None
        held_bond_w = 0.0
        for symbol, weight in weights.items():
            if weight <= _HELD:
                continue
            book = self._books.get(symbol)
            if book is None:
                continue
            if book.industry == "ETF_BOND":
                if weight > held_bond_w:
                    held_bond = symbol
                    held_bond_w = weight
                continue
            held_equity.append(symbol)

        keep: list[str] = []
        blocked: set[str] = set()
        for symbol in held_equity:
            view = views.get(symbol)
            if view is None:
                keep.append(symbol)
                continue
            failed = trend_broken(view) if exit_mode == "ride" else (trend_broken(view) or rebound(view))
            if failed:
                blocked.add(symbol)
                continue
            keep.append(symbol)

        candidates: list[tuple[float, str]] = []
        for symbol, view in views.items():
            if symbol in keep or symbol in blocked:
                continue
            if not liquid_equity(view) or not trend_ok(view) or not pullback_ok(view):
                continue
            if exit_mode in {"rebound", "ma", "rsi"} and rebound(view):
                continue
            candidates.append((score_of(view), symbol))
        candidates.sort(key=lambda item: (-item[0], item[1]))

        if len(keep) > slots:
            ranked_keep = sorted(keep, key=lambda symbol: (-_held_score(views, symbol, score_of), symbol))
            keep = ranked_keep[:slots]
        room = max(slots - len(keep), 0)
        chosen = keep + [symbol for _, symbol in candidates[:room]]

        bond = self._select_bond(views, held_bond, min_amount)
        equity_total = slot_w * len(chosen)
        bond_w = max(_INVESTED - equity_total, 0.0)
        if bond is None:
            bond_w = 0.0

        targets: list[TargetAllocation] = []
        for symbol in chosen:
            view = views.get(symbol)
            targets.append(
                TargetAllocation(
                    symbol=symbol,
                    target_weight=slot_w,
                    asset_type="ETF",
                    score=_finite_score(views, symbol, score_of),
                    limit_guard_pct=guard,
                    stop_loss_pct=stop if stop > 0.0 else None,
                    take_profit_pct=take if use_take else None,
                    indicators=_indicators(view),
                    rationale="uptrend pullback slot",
                )
            )
        if bond is not None and bond_w > 0.0:
            view = views.get(bond)
            targets.append(
                TargetAllocation(
                    symbol=bond,
                    target_weight=bond_w,
                    asset_type="ETF",
                    score=0.0,
                    limit_guard_pct=guard,
                    stop_loss_pct=None,
                    take_profit_pct=None,
                    indicators=_indicators(view),
                    rationale="idle sleeve in most liquid bond ETF",
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets

    def _select_bond(
        self,
        views: dict[str, dict[str, Any]],
        held_bond: str | None,
        min_amount: float,
    ) -> str | None:
        ranked: list[tuple[float, str]] = []
        for symbol, view in views.items():
            if view["industry"] != "ETF_BOND" or view["suspended"]:
                continue
            amt20 = view["amt20"]
            if amt20 is None or float(amt20) < min_amount:
                continue
            ranked.append((float(amt20), symbol))
        if not ranked:
            return held_bond if held_bond in self._books else None
        ranked.sort(key=lambda item: (-item[0], item[1]))
        best_amt, best = ranked[0]
        if held_bond is not None:
            for amt, symbol in ranked:
                if symbol == held_bond and amt >= _BOND_KEEP * best_amt:
                    return held_bond
        return best

    def _view(
        self,
        symbol: str,
        session: date,
        *,
        rsi_n: int,
        ma_trend: int,
        ma_fast: int,
        ret_lookback: int,
    ) -> dict[str, Any] | None:
        book = self._books.get(symbol)
        if book is None:
            return None
        i = book.pos.get(session)
        if i is None:
            return None
        px = book.px[i]
        ma_s = book.mean(book.ps, i, ma_trend)
        ma_f = book.mean(book.ps, i, ma_fast)
        ma10 = book.mean(book.ps, i, 10)
        ma20 = book.mean(book.ps, i, 20)
        atr10 = book.mean(book.tr_ps, i, 10)
        amt20 = book.mean(book.amt_ps, i, 20)
        vol3 = book.mean(book.vol_ps, i, 3)
        vol20 = book.mean(book.vol_ps, i, 20)
        vol_ratio = None if vol3 is None or vol20 is None or vol20 <= 0.0 else vol3 / vol20
        zed = None
        if ma10 is not None and atr10 is not None and atr10 > 1e-12:
            zed = (px - ma10) / atr10
        rsi_series = book.rsi.get(rsi_n)
        rsi = rsi_series[i] if rsi_series is not None and i < len(rsi_series) else None
        return {
            "px": px,
            "rsi": rsi,
            "ma_trend": ma_s,
            "ma_fast": ma_f,
            "ma20": ma20,
            "ret_k": book.ret(i, ret_lookback),
            "ret60": book.ret(i, 60),
            "vol_ratio": vol_ratio,
            "amt20": amt20,
            "z": zed,
            "industry": book.industry,
            "suspended": book.suspended[i] or vol20 == 0.0,
        }


def _num(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in {float("inf"), float("-inf")}:
        return default
    return number


def _clamp_int(value: Any, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = low
    return max(low, min(high, number))


def _indicators(view: dict[str, Any] | None) -> dict[str, float]:
    if view is None:
        return {}
    out: dict[str, float] = {}
    for key in ("rsi", "ma_trend", "ma_fast", "ret_k", "ret60", "vol_ratio", "amt20", "z", "px"):
        value = view.get(key)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number == number and number not in {float("inf"), float("-inf")}:
            out[key] = number
    return out


def _held_score(views: dict[str, dict[str, Any]], symbol: str, score_of: Any) -> float:
    view = views.get(symbol)
    if view is None:
        return 0.0
    return float(score_of(view))


def _finite_score(views: dict[str, dict[str, Any]], symbol: str, score_of: Any) -> float:
    view = views.get(symbol)
    if view is None:
        return 0.0
    return float(score_of(view))
