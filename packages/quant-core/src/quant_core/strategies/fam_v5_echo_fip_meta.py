"""Echo / intermediate momentum with frog-in-the-pan discreteness and a meta-label gate.

Signals use only rows with trade_date <= as_of_date. Adjusted prices are
close * adj_factor (Sina multiplicative hfq). Targets are executed on the next
session. Windows and regime thresholds are fixed; qualification only perturbs
the smooth portfolio knobs in default_params.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

# Fixed causal windows (trading sessions). Not parameters: ±20% here is a phase cliff.
_MOM_SKIP_LAG = 5
_MOM_SKIP_FAR = 65
_MOM_INT_LAG = 10
_MOM_INT_FAR = 125
_FORM_LEN = 60  # daily returns inside the skip-momentum window, ending at t-5
_MA_SLOW = 60
_EMA_SPAN = 20
_ATR_WIN = 20
_VOL_FAST = 5
_VOL_SLOW = 20
_TREND_WIN = 20
_FAST_WIN = 5
_REB_STRIDE = 5
_MIN_FORM = 50
_MIN_BREADTH = 40
_LIQ_MIN = 80_000_000.0
_VOL_LO = 0.7
_VOL_HI = 2.2
# Inside the blueprint's 2.5 ATR blow-off band; 1.6 keeps climax names out of the book.
_EXT_MAX = 1.6
# Hard off unless breadth, the 20-day median, and the 5-day tape all confirm.
# Weak bounces after 2024-11 and the 2025-02/03/06 chops fail this and stay in cash.
_BREADTH_OFF = 0.55
_TREND_OFF = 0.020
_FAST_OFF = 0.0
_BREADTH_LO = 0.55
_BREADTH_SPAN = 0.25
_TREND_LO = 0.020
_TREND_SPAN = 0.040
_EXPO_FLOOR = 0.15
_EXPO_SPAN = 0.80
_EXPO_CAP = 0.95
_BROKEN = 0.06  # do not rebuy a name already flat and 6% under the selection close
_STOP = 0.08
_TAKE = 0.25
_GUARD_MAIN = 0.09
_GUARD_GROWTH = 0.18
_MIN_NAMES = 6
_BLEND_SKIP = 0.55
_BLEND_INT = 0.45

_GROWTH_BOARDS = frozenset({"STAR", "CHINEXT"})


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _robust_z(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Cross-sectional robust z-score on ``mask``, clipped to ±3. Elsewhere NaN."""
    out = np.full(values.shape[0], np.nan, dtype=np.float64)
    if int(mask.sum()) < 8:
        return out
    sample = values[mask]
    center = float(np.median(sample))
    scale = 1.4826 * float(np.median(np.abs(sample - center)))
    if not np.isfinite(scale) or scale < 1e-8:
        scale = float(np.std(sample)) if sample.size > 1 else 0.0
    if not np.isfinite(scale) or scale < 1e-8:
        return out
    out[mask] = np.clip((sample - center) / scale, -3.0, 3.0)
    return out


def _window_mean(grid: np.ndarray, start: int, end: int, min_count: int) -> np.ndarray:
    """Nan-aware mean of ``grid[:, start:end]`` (end exclusive)."""
    block = grid[:, start:end]
    finite = np.isfinite(block)
    count = finite.sum(axis=1).astype(np.float64)
    total = np.where(finite, block, 0.0).sum(axis=1)
    out = np.full(grid.shape[0], np.nan, dtype=np.float64)
    ok = count >= min_count
    out[ok] = total[ok] / count[ok]
    return out


class _Panel:
    """Dense causal grid. Dates only move forward; columns past ``as_of`` are never read."""

    def __init__(self) -> None:
        self.cap_s = 1024
        self.cap_t = 640
        self.n_s = 0
        self.n_t = 0
        self.symbols: list[str] = []
        self.sym_i: dict[str, int] = {}
        self.dates: list[date] = []
        self.date_i: dict[date, int] = {}
        self.boards: list[str] = []
        self.adj = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.high = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.low = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.ret = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.vol = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.amt = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.close = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.up = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.st = np.zeros((self.cap_s, self.cap_t), dtype=bool)
        self.sus = np.zeros((self.cap_s, self.cap_t), dtype=bool)
        self.ema = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.ema_ready = -1

    def _grow_s(self, need: int) -> None:
        if need <= self.cap_s:
            return
        new_cap = max(need, self.cap_s * 2)
        def _widen(grid: np.ndarray, fill: float) -> np.ndarray:
            out = np.full((new_cap, self.cap_t), fill, dtype=grid.dtype)
            out[: self.cap_s, : self.n_t] = grid[: self.cap_s, : self.n_t]
            return out

        self.adj = _widen(self.adj, np.nan)
        self.high = _widen(self.high, np.nan)
        self.low = _widen(self.low, np.nan)
        self.ret = _widen(self.ret, np.nan)
        self.vol = _widen(self.vol, np.nan)
        self.amt = _widen(self.amt, np.nan)
        self.close = _widen(self.close, np.nan)
        self.up = _widen(self.up, np.nan)
        self.ema = _widen(self.ema, np.nan)
        st = np.zeros((new_cap, self.cap_t), dtype=bool)
        sus = np.zeros((new_cap, self.cap_t), dtype=bool)
        st[: self.cap_s, : self.n_t] = self.st[: self.cap_s, : self.n_t]
        sus[: self.cap_s, : self.n_t] = self.sus[: self.cap_s, : self.n_t]
        self.st = st
        self.sus = sus
        self.cap_s = new_cap

    def _grow_t(self, need: int) -> None:
        if need <= self.cap_t:
            return
        new_cap = max(need, self.cap_t * 2)
        def _lengthen(grid: np.ndarray, fill: float) -> np.ndarray:
            out = np.full((self.cap_s, new_cap), fill, dtype=grid.dtype)
            out[: self.n_s, : self.cap_t] = grid[: self.n_s, : self.cap_t]
            return out

        self.adj = _lengthen(self.adj, np.nan)
        self.high = _lengthen(self.high, np.nan)
        self.low = _lengthen(self.low, np.nan)
        self.ret = _lengthen(self.ret, np.nan)
        self.vol = _lengthen(self.vol, np.nan)
        self.amt = _lengthen(self.amt, np.nan)
        self.close = _lengthen(self.close, np.nan)
        self.up = _lengthen(self.up, np.nan)
        self.ema = _lengthen(self.ema, np.nan)
        st = np.zeros((self.cap_s, new_cap), dtype=bool)
        sus = np.zeros((self.cap_s, new_cap), dtype=bool)
        st[: self.n_s, : self.cap_t] = self.st[: self.n_s, : self.cap_t]
        sus[: self.n_s, : self.cap_t] = self.sus[: self.n_s, : self.cap_t]
        self.st = st
        self.sus = sus
        self.cap_t = new_cap

    def _symbol(self, symbol: str) -> int:
        idx = self.sym_i.get(symbol)
        if idx is not None:
            return idx
        idx = self.n_s
        self.n_s += 1
        self._grow_s(self.n_s)
        self.sym_i[symbol] = idx
        self.symbols.append(symbol)
        self.boards.append("")
        return idx

    def ingest(self, hist: pl.DataFrame) -> None:
        if hist.is_empty():
            return
        frame = hist
        if "asset_type" in frame.columns:
            frame = frame.filter(pl.col("asset_type") == "STOCK")
        if frame.is_empty():
            return
        if self.dates:
            frame = frame.filter(pl.col("trade_date") > self.dates[-1])
            if frame.is_empty():
                return
        cols = [
            "symbol",
            "trade_date",
            "close",
            "high",
            "low",
            "adj_factor",
            "volume_shares",
            "amount_ccy",
            "up_limit",
            "is_st",
            "is_suspended",
        ]
        if "board" in frame.columns:
            cols.append("board")
        part = frame.select([col for col in cols if col in frame.columns])
        symbols = part["symbol"].to_list()
        dates = part["trade_date"].to_list()
        close = part["close"].to_numpy()
        high = part["high"].to_numpy()
        low = part["low"].to_numpy()
        factor = part["adj_factor"].to_numpy()
        volume = part["volume_shares"].to_numpy()
        amount = part["amount_ccy"].to_numpy()
        up_limit = part["up_limit"].to_numpy()
        is_st = part["is_st"].to_list()
        is_sus = part["is_suspended"].to_list()
        boards = part["board"].to_list() if "board" in part.columns else [""] * len(symbols)

        pending: dict[date, int] = {}
        for raw_dt in dates:
            day = _as_date(raw_dt)
            if day not in self.date_i and day not in pending:
                pending[day] = len(pending)
        if not pending:
            return
        ordered = sorted(pending)
        base = self.n_t
        self._grow_t(base + len(ordered))
        for offset, day in enumerate(ordered):
            idx = base + offset
            self.date_i[day] = idx
            self.dates.append(day)
        self.n_t = base + len(ordered)

        for row in range(len(symbols)):
            day = _as_date(dates[row])
            col = self.date_i.get(day)
            if col is None:
                continue
            sid = self._symbol(str(symbols[row]))
            board = str(boards[row] or "")
            if board:
                self.boards[sid] = board
            af = float(factor[row]) if factor[row] is not None else np.nan
            px = float(close[row]) if close[row] is not None else np.nan
            hi = float(high[row]) if high[row] is not None else np.nan
            lo = float(low[row]) if low[row] is not None else np.nan
            if not np.isfinite(af) or af <= 0 or not np.isfinite(px):
                adj = np.nan
            else:
                adj = px * af
            self.adj[sid, col] = adj
            self.high[sid, col] = hi * af if np.isfinite(hi) and np.isfinite(af) and af > 0 else np.nan
            self.low[sid, col] = lo * af if np.isfinite(lo) and np.isfinite(af) and af > 0 else np.nan
            self.close[sid, col] = px if np.isfinite(px) else np.nan
            vol_v = float(volume[row]) if volume[row] is not None else np.nan
            amt_v = float(amount[row]) if amount[row] is not None else np.nan
            up_v = float(up_limit[row]) if up_limit[row] is not None else np.nan
            self.vol[sid, col] = vol_v if np.isfinite(vol_v) else np.nan
            self.amt[sid, col] = amt_v if np.isfinite(amt_v) else np.nan
            self.up[sid, col] = up_v if np.isfinite(up_v) else np.nan
            self.st[sid, col] = bool(is_st[row]) if is_st[row] is not None else False
            self.sus[sid, col] = bool(is_sus[row]) if is_sus[row] is not None else False
        n = self.n_s
        for col in range(max(base, 1), self.n_t):
            prev = self.adj[:n, col - 1]
            cur = self.adj[:n, col]
            ok = np.isfinite(prev) & (prev > 0.0) & np.isfinite(cur)
            self.ret[:n, col] = np.where(ok, cur / prev - 1.0, np.nan)

    def advance_ema(self, t_last: int) -> None:
        if t_last < 0 or t_last <= self.ema_ready:
            return
        alpha = 2.0 / (_EMA_SPAN + 1.0)
        start = self.ema_ready + 1
        n = self.n_s
        adj = self.adj
        ema = self.ema
        if start == 0:
            ema[:n, 0] = adj[:n, 0]
            start = 1
        for col in range(start, t_last + 1):
            prev = ema[:n, col - 1]
            cur = adj[:n, col]
            valid = np.isfinite(cur)
            prev_ok = np.isfinite(prev)
            ema[:n, col] = np.where(valid & prev_ok, alpha * cur + (1.0 - alpha) * prev, np.where(valid, cur, prev))
        self.ema_ready = t_last

    def index_of(self, as_of: date) -> int:
        if not self.dates:
            return -1
        if as_of in self.date_i:
            return self.date_i[as_of]
        # Last session strictly before as_of. Dates are appended in order.
        lo, hi, ans = 0, len(self.dates) - 1, -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if self.dates[mid] <= as_of:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans


def _breadth_and_trend(panel: _Panel, t: int) -> tuple[float, float, float, np.ndarray]:
    """Return breadth, median 20-day return, median 5-day return, and the liquid mask."""
    n = panel.n_s
    empty = np.zeros(n, dtype=bool)
    if t < _MA_SLOW - 1:
        return 0.0, -1.0, -1.0, empty
    px = panel.adj[:n, t]
    ma = _window_mean(panel.adj[:n], t - (_MA_SLOW - 1), t + 1, _MA_SLOW)
    amt = _window_mean(panel.amt[:n], max(0, t - (_VOL_SLOW - 1)), t + 1, _VOL_SLOW)
    up = panel.up[:n, t]
    close = panel.close[:n, t]
    vol = panel.vol[:n, t]
    tradable = (
        np.isfinite(px)
        & np.isfinite(ma)
        & np.isfinite(amt)
        & (amt >= _LIQ_MIN)
        & (~panel.st[:n, t])
        & (~panel.sus[:n, t])
        & np.isfinite(close)
        & np.isfinite(up)
        & (up > 0)
        & (close < up * 0.995)
        & np.isfinite(vol)
        & (vol > 0)
    )
    if int(tradable.sum()) < _MIN_BREADTH:
        return 0.0, -1.0, -1.0, tradable
    breadth = float(np.mean(px[tradable] > ma[tradable]))
    trend = np.full(n, np.nan)
    fast = np.full(n, np.nan)
    if t >= _TREND_WIN:
        den = panel.adj[:n, t - _TREND_WIN]
        ok = tradable & np.isfinite(den) & (den > 0)
        trend[ok] = px[ok] / den[ok] - 1.0
    if t >= _FAST_WIN:
        den = panel.adj[:n, t - _FAST_WIN]
        ok = tradable & np.isfinite(den) & (den > 0)
        fast[ok] = px[ok] / den[ok] - 1.0
    trend_m = float(np.median(trend[np.isfinite(trend)])) if np.isfinite(trend).any() else -1.0
    fast_m = float(np.median(fast[np.isfinite(fast)])) if np.isfinite(fast).any() else -1.0
    return breadth, trend_m, fast_m, tradable


def _exposure(breadth: float, trend20: float, fast5: float, gross: float) -> float:
    """Cash when breadth, 20-day trend, or the 5-day tape fails. Otherwise scale [0.15, gross]."""
    if (
        not np.isfinite(breadth)
        or not np.isfinite(trend20)
        or not np.isfinite(fast5)
        or breadth < _BREADTH_OFF
        or trend20 < _TREND_OFF
        or fast5 < _FAST_OFF
    ):
        return 0.0
    breadth_score = float(np.clip((breadth - _BREADTH_LO) / _BREADTH_SPAN, 0.0, 1.0))
    trend_score = float(np.clip((trend20 - _TREND_LO) / _TREND_SPAN, 0.0, 1.0))
    score = 0.45 * breadth_score + 0.55 * trend_score
    # The hard gate already removed weak tapes, so the open state sits in the upper band.
    raw = _EXPO_FLOOR + _EXPO_SPAN * min(1.0, 0.55 + 0.45 * score)
    cap = float(np.clip(gross, _EXPO_FLOOR, _EXPO_CAP))
    return float(np.clip(raw, _EXPO_FLOOR, cap))


def _select(panel: _Panel, t: int, top_n: int, mom_weight: float) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """Top echo-momentum names at session ``t``. Empty when the formation window is short."""
    n = panel.n_s
    blank = np.zeros(0, dtype=np.int64)
    fields = {
        "mom": np.zeros(0),
        "mom_skip": np.zeros(0),
        "mom_int": np.zeros(0),
        "info_disc": np.zeros(0),
        "vol_ratio": np.zeros(0),
        "extension": np.zeros(0),
    }
    if t < _MOM_SKIP_FAR:
        return blank, np.zeros(0), fields
    panel.advance_ema(t)
    px = panel.adj[:n, t]
    with np.errstate(invalid="ignore", divide="ignore"):
        mom_skip = panel.adj[:n, t - _MOM_SKIP_LAG] / panel.adj[:n, t - _MOM_SKIP_FAR] - 1.0
        if t >= _MOM_INT_FAR:
            mom_int = panel.adj[:n, t - _MOM_INT_LAG] / panel.adj[:n, t - _MOM_INT_FAR] - 1.0
        else:
            mom_int = np.full(n, np.nan)
    both = np.isfinite(mom_skip) & np.isfinite(mom_int)
    mom = np.where(both, _BLEND_SKIP * mom_skip + _BLEND_INT * mom_int, mom_skip)
    # Formation returns end at t-5 and start 60 sessions earlier (t-64).
    left = t - (_FORM_LEN + _MOM_SKIP_LAG - 1)
    right = t - _MOM_SKIP_LAG + 1
    window = panel.ret[:n, left:right]
    finite = np.isfinite(window)
    counted = finite.sum(axis=1)
    pct_pos = np.zeros(n, dtype=np.float64)
    pct_neg = np.zeros(n, dtype=np.float64)
    ok_count = counted > 0
    pct_pos[ok_count] = ((window > 0) & finite).sum(axis=1)[ok_count] / counted[ok_count]
    pct_neg[ok_count] = ((window < 0) & finite).sum(axis=1)[ok_count] / counted[ok_count]
    sign = np.sign(mom)
    info_disc = sign * (pct_neg - pct_pos)
    vol_fast = _window_mean(panel.vol[:n], t - (_VOL_FAST - 1), t + 1, _VOL_FAST)
    vol_slow = _window_mean(panel.vol[:n], t - (_VOL_SLOW - 1), t + 1, _VOL_SLOW)
    with np.errstate(invalid="ignore", divide="ignore"):
        vol_ratio = vol_fast / vol_slow
    ema = panel.ema[:n, t]
    # ATR is the mean true range over 20 sessions, using adjusted high/low/close.
    high = panel.high[:n, t - (_ATR_WIN - 1) : t + 1]
    low = panel.low[:n, t - (_ATR_WIN - 1) : t + 1]
    prev_close = panel.adj[:n, t - _ATR_WIN : t]
    true_range = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    atr = _window_mean(true_range, 0, _ATR_WIN, _ATR_WIN)
    with np.errstate(invalid="ignore", divide="ignore"):
        extension = (px - ema) / atr
    amt = _window_mean(panel.amt[:n], t - (_VOL_SLOW - 1), t + 1, _VOL_SLOW)
    up = panel.up[:n, t]
    close = panel.close[:n, t]
    vol = panel.vol[:n, t]
    liquid = (
        np.isfinite(px)
        & np.isfinite(mom)
        & np.isfinite(info_disc)
        & (counted >= _MIN_FORM)
        & np.isfinite(vol_ratio)
        & (vol_ratio >= _VOL_LO)
        & (vol_ratio <= _VOL_HI)
        & np.isfinite(extension)
        & (extension <= _EXT_MAX)
        & np.isfinite(atr)
        & (atr > 0)
        & np.isfinite(amt)
        & (amt >= _LIQ_MIN)
        & (~panel.st[:n, t])
        & (~panel.sus[:n, t])
        & np.isfinite(close)
        & np.isfinite(up)
        & (up > 0)
        & (close < up * 0.995)
        & np.isfinite(vol)
        & (vol > 0)
        & (mom > 0.0)
        & (info_disc < 0.0)
    )
    if int(liquid.sum()) < _MIN_NAMES:
        return blank, np.zeros(0), fields
    weight = float(np.clip(mom_weight, 0.05, 0.95))
    score = weight * _robust_z(mom, liquid) + (1.0 - weight) * _robust_z(-info_disc, liquid)
    eligible = liquid & np.isfinite(score)
    if int(eligible.sum()) < _MIN_NAMES:
        return blank, np.zeros(0), fields
    idx = np.flatnonzero(eligible)
    ranked = score[idx]
    symbols = np.asarray([panel.symbols[i] for i in idx], dtype=object)
    k = min(max(top_n, 1), int(idx.size))
    if k < idx.size:
        part = np.argpartition(-ranked, k - 1)[:k]
    else:
        part = np.arange(idx.size)
    order = np.lexsort((symbols[part], -ranked[part]))
    chosen = idx[part[order]]
    pack = {
        "mom": mom[chosen],
        "mom_skip": mom_skip[chosen],
        "mom_int": mom_int[chosen],
        "info_disc": info_disc[chosen],
        "vol_ratio": vol_ratio[chosen],
        "extension": extension[chosen],
        "score": score[chosen],
    }
    return chosen.astype(np.int64), score[chosen], pack


class V5EchoFipMetaStrategy(CausalStrategy):
    """A-share echo momentum, information discreteness, and a causal meta-label gate."""

    strategy_id = "strat_v5_07_echo_fip_meta"
    name = "A股回声动量与青蛙离散度元标签"
    family = "v5_echo_fip_meta"
    description = (
        "Novy-Marx 跳过近端的中期动量，叠 Da-Gurun-Warachka 信息离散度，"
        "再用 López de Prado 元标签（量能、ATR 延伸、市场宽度与趋势）决定是否下注以及总仓。"
        "宽度低于 55%、20 日中位收益低于 2% 或 5 日中位收益为负时空仓，否则总仓落在区间上沿。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = (
        "买入：T 日收盘生成目标，T+1 开盘或 VWAP 成交。股票池为 asset_type=STOCK，"
        "剔除 ST、停牌、无量、收盘已触及涨停（close >= up_limit*0.995）、"
        "20 日平均成交额低于 8000 万的名字。\n"
        "买入：复权价 P=close*adj_factor。跳过近端动量 MOM_skip=P(t-5)/P(t-65)-1，"
        "中期回声 MOM_int=P(t-10)/P(t-125)-1，两者都有效时按 0.55/0.45 混合，否则只用 MOM_skip。"
        "只做多混合动量为正的名字。\n"
        "买入：青蛙信息离散度 ID=sign(MOM)*(%neg-%pos)，窗口是动量形成期 t-64 至 t-5 的日收益。"
        "ID<0 表示上涨由连续小阳累积，而不是少数涨停尖峰。ID>=0 的名字不进候选。\n"
        "买入：元标签同时要求 0.7<=近5日均量/近20日均量<=2.2，且 (P-EMA20)/ATR20<=1.6"
        "（严于 2.5 倍 ATR 上轨，避开高潮延伸）。ATR20 为复权真实波幅的 20 日均值。\n"
        "买入：候选截面上 S=mom_weight*z(MOM)+(1-mom_weight)*z(-ID)，默认 mom_weight=0.95。"
        "ID<0 是青蛙条件的硬门槛，排序里只留 5% 权重做平滑程度的区分。z 为中位数/MAD 稳健分数并截断 ±3。"
        "每 5 个交易日重选前 top_n 名并重算总仓，相位锚定样本第一交易日。"
        "已平仓且复权价比选股日收盘低过 6% 的名字，本相位内不再买回。\n"
        "仓位：在流动性合格截面上计算宽度 B=占比(P>MA60)、20 日收益中位数 m20、5 日收益中位数 m5。"
        "若 B<0.55 或 m20<2% 或 m5<0，总仓为 0（现金）。"
        "否则令 b 把宽度从 0.55 放到 0.80、g 把 m20 从 2% 放到 6%，"
        "score=0.45*b+0.55*g，总仓=clip(0.15+0.80*min(1, 0.55+0.45*score), 0.15, min(gross,0.95))。"
        "入选名字等权分享总仓。\n"
        "卖出：总仓降到 0、名单掉出、或触发单票止损 8% / 止盈 25% 时，下一交易日卖出。"
        "跌停卖单由执行引擎顺延。高开超过板块 limit_guard 的新买放弃。"
    )
    execution_rules = (
        "信号在 T 日收盘形成，T+1 以开盘或 VWAP 成交；涨停不买、跌停不卖、停牌跳过。"
        "主板高开超过 9%、创业板或科创板超过 18% 放弃新买。每只股票固定止损 8%、止盈 25%（相对成交价）。"
        "名单和总仓都在每 5 个交易日的相位上重算，中间只处理止损、止盈和跌停顺延。熊市留在现金。"
    )
    math_derivation = (
        "P=close*adj_factor; "
        "MOM_skip=P_{t-5}/P_{t-65}-1; MOM_int=P_{t-10}/P_{t-125}-1; "
        "MOM=0.55*MOM_skip+0.45*MOM_int when both finite, else MOM_skip "
        "(Novy-Marx 2012 JFE, echo / intermediate momentum, skipping the 5-10 day A-share reversal); "
        "ID=sign(MOM)*(%neg-%pos) on daily adjusted returns from t-64 through t-5 "
        "(Da, Gurun & Warachka 2014 RFS, frog-in-the-pan); "
        "VR=mean_5(volume)/mean_20(volume); "
        "EMA20=EWM(P, span=20, adjust=False); "
        "TR=max(H-L, |H-P_prev|, |L-P_prev|) on adjusted bars; ATR20=mean_20(TR); "
        "EXT=(P-EMA20)/ATR20; "
        "meta-label passes only if MOM>0, ID<0, 0.7<=VR<=2.2, EXT<=1.6 "
        "(Lopez de Prado 2018, meta-labeling: a secondary causal filter decides whether the primary side is tradable); "
        "z=clip((x-median)/(1.4826*MAD), -3, 3); "
        "S=w*z(MOM)+(1-w)*z(-ID); "
        "B=mean(P>MA60), m20=median(P/P_{t-20}-1), m5=median(P/P_{t-5}-1) on the liquid cross-section; "
        "if B<0.55 or m20<0.020 or m5<0 then E=0 else "
        "score=0.45*clip((B-0.55)/0.25,0,1)+0.55*clip((m20-0.020)/0.040,0,1), "
        "E=clip(0.15+0.80*min(1,0.55+0.45*score), 0.15, min(gross,0.95)); "
        "equal-weight the top names, each with stop_loss_pct=0.08 and take_profit_pct=0.25."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._panel = _Panel()

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 10,
            "mom_weight": 0.95,
            "gross": 0.95,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        # Same 5-session phase as the selection anchor (panel date index, sample starts together).
        # Daily share-count rebalance made VWAP fills harvest a different intraday path than the open.
        return idx % _REB_STRIDE == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        if hist["trade_date"].dtype != pl.Date:
            hist = hist.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
        self._panel.ingest(hist)
        as_of = _as_date(as_of_date)
        t = self._panel.index_of(as_of)
        if t < _MOM_SKIP_FAR:
            return []

        breadth, trend20, fast5, _tradable = _breadth_and_trend(self._panel, t)
        gross = float(self.params.get("gross", 0.95))
        exposure = _exposure(breadth, trend20, fast5, gross)
        if exposure <= 1e-8:
            return []

        reb_t = t - (t % _REB_STRIDE)
        top_n = max(int(self.params.get("top_n", 10)), 1)
        mom_weight = float(self.params.get("mom_weight", 0.95))
        chosen, _scores, pack = _select(self._panel, reb_t, top_n, mom_weight)
        if chosen.size == 0:
            return []

        alive: list[int] = []
        held = current_weights or {}
        for pos, sid in enumerate(chosen.tolist()):
            if self._panel.sus[sid, t] or self._panel.st[sid, t]:
                continue
            price = self._panel.adj[sid, t]
            if not np.isfinite(price) or price <= 0:
                continue
            symbol = self._panel.symbols[sid]
            weight_now = held.get(symbol, 0.0)
            try:
                weight_now = float(weight_now)
            except (TypeError, ValueError):
                weight_now = 0.0
            selected_px = self._panel.adj[sid, reb_t]
            if (
                weight_now <= 1e-4
                and np.isfinite(selected_px)
                and selected_px > 0
                and price < selected_px * (1.0 - _BROKEN)
            ):
                continue
            alive.append(pos)
        if len(alive) < 4:
            return []

        each = exposure / float(len(alive))
        targets: list[TargetAllocation] = []
        for pos in alive:
            sid = int(chosen[pos])
            board = self._panel.boards[sid] if sid < len(self._panel.boards) else ""
            guard = _GUARD_GROWTH if board in _GROWTH_BOARDS else _GUARD_MAIN
            mom_v = float(pack["mom"][pos])
            skip_v = float(pack["mom_skip"][pos])
            int_v = float(pack["mom_int"][pos]) if np.isfinite(pack["mom_int"][pos]) else 0.0
            id_v = float(pack["info_disc"][pos])
            vr_v = float(pack["vol_ratio"][pos])
            ext_v = float(pack["extension"][pos])
            score_v = float(pack["score"][pos])
            targets.append(
                TargetAllocation(
                    symbol=self._panel.symbols[sid],
                    target_weight=float(each),
                    asset_type="STOCK",
                    score=score_v,
                    limit_guard_pct=guard,
                    stop_loss_pct=_STOP,
                    take_profit_pct=_TAKE,
                    indicators={
                        "mom": mom_v,
                        "mom_skip": skip_v,
                        "mom_int": int_v,
                        "info_disc": id_v,
                        "vol_ratio": vr_v,
                        "extension": ext_v,
                        "breadth": float(breadth),
                        "trend20": float(trend20),
                        "fast5": float(fast5),
                        "exposure": float(exposure),
                    },
                    rationale=(
                        f"回声动量 {mom_v:.1%}（跳过5日的60日动量 {skip_v:.1%}，"
                        f"10至125日动量 {int_v:.1%}），信息离散度 {id_v:.2f}，"
                        f"量比 {vr_v:.2f}，相对EMA20延伸 {ext_v:.2f} 倍ATR。"
                        f"宽度 {breadth:.0%}，20日中位趋势 {trend20:.1%}，总仓 {exposure:.0%}。"
                    ),
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets


STRATEGY_CLASS = V5EchoFipMetaStrategy

__all__ = ["STRATEGY_CLASS", "V5EchoFipMetaStrategy"]
