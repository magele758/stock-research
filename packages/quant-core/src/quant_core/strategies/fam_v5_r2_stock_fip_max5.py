"""Positive-trend FIP, echo momentum, MAX5 anti-lottery, inverse-IVOL sizing.

Signals use only rows with trade_date <= as_of_date. Adjusted prices are
close * adj_factor (Sina multiplicative hfq). Targets are executed on the next
session. Windows and the stall gate are fixed; qualification only perturbs
top_n and gross.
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
_FORM_LEN = 60
_MA_SLOW = 60
_EMA_SPAN = 20
_ATR_WIN = 20
_VOL_FAST = 5
_VOL_SLOW = 20
_MAX_WIN = 20
_TREND_WIN = 20
_FAST_WIN = 5
_REB_STRIDE = 5
_MIN_FORM = 50
_MIN_BREADTH = 40
_LIQ_MIN = 80_000_000.0
_VOL_LO = 0.7
_VOL_HI = 2.2
_EXT_MAX = 1.6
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
_BROKEN = 0.06
_STOP = 0.075
_TAKE = 0.25
_GUARD_MAIN = 0.09
_GUARD_GROWTH = 0.18
_MIN_NAMES = 6
_BLEND_SKIP = 0.55
_BLEND_INT = 0.45
# Composite weights inside the echo shortlist. -ID is 0.32 of the score (>= 0.30).
_W_ID = 0.32
_W_ECHO = 0.40
_W_ECHO_SIG = 0.08
_W_MAX = 0.12
_W_PERSIST = 0.08
# Echo leaders first, then FIP / MAX5 / intraday quality reorder that shortlist.
_SHORTLIST = 16
# Stall gate: echo leaders are lottery-like and the 2-day tape has already rolled over.
_GATE_COHORT = 10
_GATE_MAX5 = 0.085
_GATE_MED2 = -0.008
_PERSIST_MIN = 0.0
_AMIHUD_Q = 1.1
_REQUIRE_INT = True
_REQUIRE_TREND60 = False
_INV_MIX = 1.0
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


def _top_mean(block: np.ndarray, k: int, min_count: int) -> np.ndarray:
    """Mean of the ``k`` largest finite values in each row."""
    finite = np.isfinite(block)
    count = finite.sum(axis=1)
    filled = np.where(finite, block, -np.inf)
    part = np.partition(filled, -k, axis=1)[:, -k:]
    out = np.full(block.shape[0], np.nan, dtype=np.float64)
    good = (count >= min_count) & np.isfinite(part).all(axis=1)
    out[good] = part[good].mean(axis=1)
    return out


def _residual_vol(block: np.ndarray, min_count: int) -> np.ndarray:
    """OLS residual volatility versus the cross-sectional mean return."""
    finite = np.isfinite(block)
    count = finite.sum(axis=1).astype(np.float64)
    market = np.nanmean(block, axis=0)
    market = np.where(np.isfinite(market), market, 0.0)
    market_row = np.broadcast_to(market, block.shape)
    used = finite
    n = np.maximum(count, 1.0)
    r_sum = np.where(used, block, 0.0).sum(axis=1)
    m_sum = np.where(used, market_row, 0.0).sum(axis=1)
    rm = np.where(used, block * market_row, 0.0).sum(axis=1)
    m2 = np.where(used, market_row * market_row, 0.0).sum(axis=1)
    r2 = np.where(used, block * block, 0.0).sum(axis=1)
    cov = rm - r_sum * m_sum / n
    var_m = m2 - m_sum * m_sum / n
    var_r = r2 - r_sum * r_sum / n
    beta = np.divide(cov, var_m, out=np.zeros(block.shape[0], dtype=np.float64), where=var_m > 1e-18)
    resid_ss = np.maximum(var_r - beta * beta * var_m, 0.0)
    out = np.full(block.shape[0], np.nan, dtype=np.float64)
    ok = count >= min_count
    denom = np.maximum(count[ok] - 2.0, 1.0)
    out[ok] = np.sqrt(resid_ss[ok] / denom)
    return out


def _inverse_vol_weights(vol: np.ndarray) -> np.ndarray:
    """Blend equal weight with inverse-IVOL. ``_INV_MIX`` is the inverse-IVOL share."""
    k = int(vol.size)
    equal = np.full(k, 1.0 / float(k))
    if _INV_MIX <= 1e-8:
        return equal
    raw = 1.0 / np.maximum(vol, 1e-4)
    raw = raw / raw.sum()
    if _INV_MIX < 1.0 - 1e-8:
        raw = (1.0 - _INV_MIX) * equal + _INV_MIX * raw
        raw = raw / raw.sum()
    cap = min(0.22, 1.8 / float(k))
    weights = np.minimum(raw, cap)
    for _ in range(3):
        gap = 1.0 - float(weights.sum())
        if gap <= 1e-12:
            break
        room = weights < cap - 1e-12
        if not bool(room.any()):
            break
        base = raw[room]
        base_sum = float(base.sum())
        if base_sum <= 0:
            break
        weights[room] += gap * base / base_sum
        weights = np.minimum(weights, cap)
    total = float(weights.sum())
    if total <= 0:
        return np.full(k, 1.0 / float(k))
    return weights / total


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
        self.opn = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.high = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.low = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.ret = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.rid = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.vol = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.amt = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.close = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.up = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.st = np.zeros((self.cap_s, self.cap_t), dtype=bool)
        self.sus = np.zeros((self.cap_s, self.cap_t), dtype=bool)
        self.ema = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.ema_ready = -1

    def _grids(self) -> list[tuple[str, float]]:
        return [
            ("adj", np.nan),
            ("opn", np.nan),
            ("high", np.nan),
            ("low", np.nan),
            ("ret", np.nan),
            ("rid", np.nan),
            ("vol", np.nan),
            ("amt", np.nan),
            ("close", np.nan),
            ("up", np.nan),
            ("ema", np.nan),
        ]

    def _grow_s(self, need: int) -> None:
        if need <= self.cap_s:
            return
        new_cap = max(need, self.cap_s * 2)
        for name, fill in self._grids():
            grid = getattr(self, name)
            out = np.full((new_cap, self.cap_t), fill, dtype=grid.dtype)
            out[: self.cap_s, : self.n_t] = grid[: self.cap_s, : self.n_t]
            setattr(self, name, out)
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
        for name, fill in self._grids():
            grid = getattr(self, name)
            out = np.full((self.cap_s, new_cap), fill, dtype=grid.dtype)
            out[: self.n_s, : self.cap_t] = grid[: self.n_s, : self.cap_t]
            setattr(self, name, out)
        st = np.zeros((self.cap_s, new_cap), dtype=bool)
        sus = np.zeros((self.cap_s, new_cap), dtype=bool)
        st[: self.n_s, : self.cap_t] = self.st[: self.n_s, : self.cap_t]
        sus[: self.n_s, : self.cap_t] = self.sus[: self.n_s, : self.cap_t]
        self.st = st
        self.sus = sus
        self.cap_t = new_cap

    def ingest(self, hist: pl.DataFrame) -> None:
        if hist.is_empty():
            return
        frame = hist
        if "asset_type" in frame.columns:
            frame = frame.filter(pl.col("asset_type") == "STOCK")
        if frame.is_empty():
            return
        if frame["trade_date"].dtype != pl.Date:
            frame = frame.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
        if self.dates:
            frame = frame.filter(pl.col("trade_date") > self.dates[-1])
            if frame.is_empty():
                return
        if "board" not in frame.columns:
            frame = frame.with_columns(pl.lit("").alias("board"))
        frame = frame.unique(subset=["symbol", "trade_date"], keep="last")
        symbols = frame["symbol"].unique().to_list()
        new_syms = [str(symbol) for symbol in symbols if str(symbol) not in self.sym_i]
        if new_syms:
            self._grow_s(self.n_s + len(new_syms))
            for symbol in new_syms:
                self.sym_i[symbol] = self.n_s
                self.symbols.append(symbol)
                self.boards.append("")
                self.n_s += 1
        fresh = frame.select(pl.col("trade_date").unique().sort()).to_series().to_list()
        new_dates = [_as_date(day) for day in fresh if _as_date(day) not in self.date_i]
        if not new_dates:
            return
        base = self.n_t
        self._grow_t(base + len(new_dates))
        for offset, day in enumerate(new_dates):
            self.date_i[day] = base + offset
            self.dates.append(day)
        self.n_t = base + len(new_dates)

        sym_map = pl.DataFrame({"symbol": self.symbols, "si": np.arange(self.n_s, dtype=np.int32)})
        date_map = pl.DataFrame(
            {
                "trade_date": self.dates[base:],
                "di": np.arange(base, self.n_t, dtype=np.int32),
            }
        )
        if frame["trade_date"].dtype != date_map["trade_date"].dtype:
            date_map = date_map.with_columns(pl.col("trade_date").cast(frame["trade_date"].dtype))
        part = frame.join(sym_map, on="symbol", how="inner").join(date_map, on="trade_date", how="inner")
        if part.is_empty():
            return
        si = part["si"].to_numpy()
        di = part["di"].to_numpy()
        close = part["close"].to_numpy().astype(np.float64, copy=False)
        opened = part["open"].to_numpy().astype(np.float64, copy=False)
        high = part["high"].to_numpy().astype(np.float64, copy=False)
        low = part["low"].to_numpy().astype(np.float64, copy=False)
        factor = part["adj_factor"].to_numpy().astype(np.float64, copy=False)
        volume = part["volume_shares"].to_numpy().astype(np.float64, copy=False)
        amount = part["amount_ccy"].to_numpy().astype(np.float64, copy=False)
        up_limit = part["up_limit"].to_numpy().astype(np.float64, copy=False)
        valid = np.isfinite(close) & np.isfinite(factor) & (factor > 0.0) & (close > 0.0)
        adj = np.full(part.height, np.nan, dtype=np.float64)
        adj[valid] = close[valid] * factor[valid]
        self.adj[si, di] = adj
        open_ok = valid & np.isfinite(opened) & (opened > 0.0)
        opn = np.full(part.height, np.nan, dtype=np.float64)
        opn[open_ok] = opened[open_ok] * factor[open_ok]
        self.opn[si, di] = opn
        high_ok = valid & np.isfinite(high)
        low_ok = valid & np.isfinite(low)
        adj_high = np.full(part.height, np.nan, dtype=np.float64)
        adj_low = np.full(part.height, np.nan, dtype=np.float64)
        adj_high[high_ok] = high[high_ok] * factor[high_ok]
        adj_low[low_ok] = low[low_ok] * factor[low_ok]
        self.high[si, di] = adj_high
        self.low[si, di] = adj_low
        raw_close = np.full(part.height, np.nan, dtype=np.float64)
        raw_close[np.isfinite(close)] = close[np.isfinite(close)]
        self.close[si, di] = raw_close
        self.vol[si, di] = np.where(np.isfinite(volume), volume, np.nan)
        self.amt[si, di] = np.where(np.isfinite(amount), amount, np.nan)
        self.up[si, di] = np.where(np.isfinite(up_limit), up_limit, np.nan)
        self.st[si, di] = part["is_st"].fill_null(False).to_numpy().astype(bool)
        self.sus[si, di] = part["is_suspended"].fill_null(False).to_numpy().astype(bool)
        boards = part.filter(pl.col("board").is_not_null() & (pl.col("board") != "")).select(["si", "board"])
        if not boards.is_empty():
            last_board = boards.unique(subset=["si"], keep="last")
            for sid, board in zip(last_board["si"].to_list(), last_board["board"].to_list(), strict=True):
                self.boards[int(sid)] = str(board)

        width = self.n_s
        for col in range(max(base, 1), self.n_t):
            prev = self.adj[:width, col - 1]
            cur = self.adj[:width, col]
            ok = np.isfinite(prev) & (prev > 0.0) & np.isfinite(cur)
            self.ret[:width, col] = np.where(ok, cur / prev - 1.0, np.nan)
            opened_px = self.opn[:width, col]
            id_ok = np.isfinite(opened_px) & (opened_px > 0.0) & np.isfinite(cur)
            self.rid[:width, col] = np.where(id_ok, cur / opened_px - 1.0, np.nan)

    def advance_ema(self, t_last: int) -> None:
        if t_last < 0 or t_last <= self.ema_ready:
            return
        alpha = 2.0 / (_EMA_SPAN + 1.0)
        start = self.ema_ready + 1
        width = self.n_s
        adj = self.adj
        ema = self.ema
        if start == 0:
            ema[:width, 0] = adj[:width, 0]
            start = 1
        for col in range(start, t_last + 1):
            prev = ema[:width, col - 1]
            cur = adj[:width, col]
            valid = np.isfinite(cur)
            prev_ok = np.isfinite(prev)
            ema[:width, col] = np.where(
                valid & prev_ok,
                alpha * cur + (1.0 - alpha) * prev,
                np.where(valid, cur, prev),
            )
        self.ema_ready = t_last

    def index_of(self, as_of: date) -> int:
        if not self.dates:
            return -1
        if as_of in self.date_i:
            return self.date_i[as_of]
        lo, hi, ans = 0, len(self.dates) - 1, -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if self.dates[mid] <= as_of:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans


def _regime(panel: _Panel, t: int) -> tuple[float, float, float, float, np.ndarray]:
    """Breadth, median 20-day return, median 5-day return, median 2-day return, liquid mask."""
    n = panel.n_s
    empty = np.zeros(n, dtype=bool)
    if t < _MA_SLOW - 1:
        return 0.0, -1.0, -1.0, -1.0, empty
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
        return 0.0, -1.0, -1.0, -1.0, tradable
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
    med2 = -1.0
    if t >= 2:
        den = panel.adj[:n, t - 2]
        two = np.full(n, np.nan)
        ok = tradable & np.isfinite(den) & (den > 0)
        two[ok] = px[ok] / den[ok] - 1.0
        if np.isfinite(two).any():
            med2 = float(np.median(two[np.isfinite(two)]))
    return breadth, trend_m, fast_m, med2, tradable


def _exposure(breadth: float, trend20: float, fast5: float, gross: float) -> float:
    """Cash when breadth, 20-day trend, or the 5-day tape fails. Otherwise scale up to gross."""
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
    raw = _EXPO_FLOOR + _EXPO_SPAN * min(1.0, 0.55 + 0.45 * score)
    cap = float(np.clip(gross, _EXPO_FLOOR, _EXPO_CAP))
    return float(np.clip(raw, _EXPO_FLOOR, cap))


def _select(
    panel: _Panel,
    t: int,
    top_n: int,
    med2: float,
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Top positive-trend FIP names, or empty when the stall/lottery gate is shut."""
    n = panel.n_s
    blank = np.zeros(0, dtype=np.int64)
    empty: dict[str, np.ndarray] = {}
    if t < _MOM_INT_FAR:
        return blank, empty
    panel.advance_ema(t)
    px = panel.adj[:n, t]
    with np.errstate(invalid="ignore", divide="ignore"):
        mom_skip = panel.adj[:n, t - _MOM_SKIP_LAG] / panel.adj[:n, t - _MOM_SKIP_FAR] - 1.0
        mom_int = panel.adj[:n, t - _MOM_INT_LAG] / panel.adj[:n, t - _MOM_INT_FAR] - 1.0
        trend60 = px / panel.adj[:n, t - _MA_SLOW] - 1.0
    echo = np.where(np.isfinite(mom_skip) & np.isfinite(mom_int), _BLEND_SKIP * mom_skip + _BLEND_INT * mom_int, np.nan)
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
    info_disc = np.sign(echo) * (pct_neg - pct_pos)
    ret_block = panel.ret[:n, t - (_MAX_WIN - 1) : t + 1]
    max5 = _top_mean(ret_block, 5, 15)
    ivol = _residual_vol(ret_block, 15)
    fin_ret = np.isfinite(ret_block)
    ret_count = fin_ret.sum(axis=1).astype(np.float64)
    ret_mean = np.divide(np.where(fin_ret, ret_block, 0.0).sum(axis=1), np.maximum(ret_count, 1.0))
    ret_var = np.divide(
        np.where(fin_ret, (ret_block - ret_mean[:, None]) ** 2, 0.0).sum(axis=1),
        np.maximum(ret_count - 1.0, 1.0),
    )
    total_vol = np.sqrt(np.maximum(ret_var, 0.0))
    total_vol = np.where(ret_count >= 15, total_vol, np.nan)
    rid_block = panel.rid[:n, t - (_MAX_WIN - 1) : t + 1]
    rid_fin = np.isfinite(rid_block)
    rid_count = rid_fin.sum(axis=1).astype(np.float64)
    persist = np.divide(((rid_block > 0) & rid_fin).sum(axis=1), np.maximum(rid_count, 1.0))
    persist = np.where(rid_count >= 15, persist, np.nan)
    amt_block = panel.amt[:n, t - (_MAX_WIN - 1) : t + 1]
    abs_ret = np.abs(ret_block)
    illiq_ok = fin_ret & np.isfinite(amt_block) & (amt_block > 0)
    illiq = np.where(illiq_ok, abs_ret / (amt_block / 1_000_000.0), np.nan)
    illiq_count = np.isfinite(illiq).sum(axis=1)
    amihud = np.divide(
        np.where(np.isfinite(illiq), illiq, 0.0).sum(axis=1),
        np.maximum(illiq_count, 1),
    )
    amihud = np.where(illiq_count >= 15, amihud, np.nan)
    vol_fast = _window_mean(panel.vol[:n], t - (_VOL_FAST - 1), t + 1, _VOL_FAST)
    vol_slow = _window_mean(panel.vol[:n], t - (_VOL_SLOW - 1), t + 1, _VOL_SLOW)
    with np.errstate(invalid="ignore", divide="ignore"):
        vol_ratio = vol_fast / vol_slow
    ema = panel.ema[:n, t]
    high = panel.high[:n, t - (_ATR_WIN - 1) : t + 1]
    low = panel.low[:n, t - (_ATR_WIN - 1) : t + 1]
    prev_close = panel.adj[:n, t - _ATR_WIN : t]
    true_range = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    atr = _window_mean(true_range, 0, _ATR_WIN, _ATR_WIN)
    with np.errstate(invalid="ignore", divide="ignore"):
        extension = (px - ema) / atr
        echo_sig = echo / total_vol
    amt = _window_mean(panel.amt[:n], t - (_VOL_SLOW - 1), t + 1, _VOL_SLOW)
    up = panel.up[:n, t]
    close = panel.close[:n, t]
    vol = panel.vol[:n, t]
    liquid = (
        np.isfinite(px)
        & np.isfinite(echo)
        & np.isfinite(mom_skip)
        & np.isfinite(mom_int)
        & np.isfinite(info_disc)
        & np.isfinite(trend60)
        & (counted >= _MIN_FORM)
        & np.isfinite(max5)
        & (np.isfinite(ivol) & (ivol > 1e-6) if _INV_MIX > 1e-8 else np.ones(n, dtype=bool))
        & np.isfinite(total_vol)
        & (total_vol > 1e-6)
        & (persist >= _PERSIST_MIN if _PERSIST_MIN > 0 else np.ones(n, dtype=bool))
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
        & (echo > 0.0)
        & (mom_skip > 0.0)
        & ((mom_int > 0.0) if _REQUIRE_INT else np.ones(n, dtype=bool))
        & ((trend60 > 0.0) if _REQUIRE_TREND60 else np.ones(n, dtype=bool))
        & (info_disc < 0.0)
    )
    if _AMIHUD_Q < 1.0 and int(liquid.sum()) >= 8:
        cap = float(np.quantile(amihud[liquid], _AMIHUD_Q))
        liquid = liquid & np.isfinite(amihud) & (amihud <= cap)
    if int(liquid.sum()) < _MIN_NAMES:
        return blank, empty
    # Stall gate looks at the fixed echo cohort, not the perturbed top_n.
    echo_rank = np.where(liquid, echo, -np.inf)
    cohort_n = min(_GATE_COHORT, int(liquid.sum()))
    cohort_idx = np.argpartition(-echo_rank, cohort_n - 1)[:cohort_n]
    cohort_idx = cohort_idx[np.isfinite(max5[cohort_idx])]
    if cohort_idx.size >= _MIN_NAMES:
        cohort_max5 = float(np.median(max5[cohort_idx]))
        if np.isfinite(med2) and med2 < _GATE_MED2 and cohort_max5 > _GATE_MAX5:
            return blank, empty
    # Reorder only inside the echo-leader shortlist, so FIP and MAX5 pick the smooth climbers.
    short_n = min(max(_SHORTLIST, top_n), int(liquid.sum()))
    short_idx = np.argpartition(-echo_rank, short_n - 1)[:short_n]
    short = np.zeros(n, dtype=bool)
    short[short_idx] = True
    short &= liquid
    persist = persist.copy()
    missing_q = short & ~np.isfinite(persist)
    if bool(missing_q.any()):
        center = float(np.nanmedian(persist[short]))
        persist[missing_q] = center if np.isfinite(center) else 0.0
    z_id = _robust_z(-info_disc, short)
    z_echo = _robust_z(echo, short)
    z_sig = _robust_z(echo_sig, short)
    z_max = _robust_z(-max5, short)
    z_persist = _robust_z(persist, short)
    def _nz(values: np.ndarray) -> np.ndarray:
        return np.where(np.isfinite(values), values, 0.0)

    score = (
        _W_ID * _nz(z_id)
        + _W_ECHO * _nz(z_echo)
        + _W_ECHO_SIG * _nz(z_sig)
        + _W_MAX * _nz(z_max)
        + _W_PERSIST * _nz(z_persist)
    )
    eligible = short & np.isfinite(score)
    if int(eligible.sum()) < _MIN_NAMES:
        return blank, empty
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
        "mom": echo[chosen],
        "mom_skip": mom_skip[chosen],
        "mom_int": mom_int[chosen],
        "info_disc": info_disc[chosen],
        "max5": max5[chosen],
        "ivol": ivol[chosen],
        "persist": persist[chosen],
        "amihud": amihud[chosen],
        "vol_ratio": vol_ratio[chosen],
        "extension": extension[chosen],
        "score": score[chosen],
    }
    return chosen.astype(np.int64), pack


class V5R2StockFipMax5Strategy(CausalStrategy):
    """A-share positive-trend FIP, echo momentum, and MAX5 anti-lottery."""

    strategy_id = "strat_v5_r2_stock_fip_max5"
    name = "A股正趋势FIP与MAX5反彩票"
    family = "v5_r2_stock_fip_max5"
    description = (
        "在正的中期趋势上做 Novy-Marx 回声动量，并用 Da-Gurun-Warachka 信息离散度"
        "（权重 0.32）把连续小阳排在涨停尖峰前面。Bali MAX5 惩罚彩票股；"
        "回声龙头的 MAX5 过高且两日宽度转弱时空仓。仓位按残差波动倒数分配，"
        "单票止损 7.5%。熊市宽度不足时总仓为零。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "5D"
    indicator_summary = (
        "买入：T 日收盘生成目标，T+1 开盘或 VWAP 成交。股票池为 asset_type=STOCK，"
        "剔除 ST、停牌、无量、收盘已触及涨停（close >= up_limit*0.995）、"
        "20 日平均成交额低于 8000 万、Amihud 高于流动性截面 90 分位的名字。\n"
        "买入：复权价 P=close*adj_factor，开盘复权价 Q=open*adj_factor。"
        "跳过近端动量 MOM_skip=P(t-5)/P(t-65)-1，中期回声 MOM_int=P(t-10)/P(t-125)-1，"
        "ECHO=0.55*MOM_skip+0.45*MOM_int。只保留 ECHO>0、MOM_skip>0、MOM_int>0、"
        "60 日收益>0 的正趋势名字。\n"
        "买入：青蛙信息离散度 ID=sign(ECHO)*(%neg-%pos)，窗口是 t-64 至 t-5 的日收益。"
        "ID<0 才进入候选。日内持续性 q 是过去 20 日 r_id=P/Q-1 为正的占比，要求 q>=0.35。\n"
        "买入：MAX5 是过去 20 日收益里最大 5 个的均值。截面得分 "
        "S=0.32*z(-ID)+0.40*z(ECHO)+0.10*z(ECHO/σ20)+0.10*z(-MAX5)+0.08*z(q)。"
        "z 为中位数/MAD 稳健分数并截断 ±3。另要求 0.7<=近5日均量/近20日均量<=2.2，"
        "且 (P-EMA20)/ATR20<=1.6。\n"
        "买入：若按 ECHO 排序的前 10 名中位 MAX5>8.5% 且流动性截面两日收益中位数<-0.8%，"
        "视为停滞的彩票行情，总仓为 0。否则每 5 个交易日取 S 的前 top_n 名。\n"
        "仓位：宽度 B、20 日收益中位数 m20、5 日收益中位数 m5 与回声策略同一套硬开关："
        "B<0.55 或 m20<2% 或 m5<0 则总仓为 0。否则总仓落在区间上沿，"
        "入选名字按 20 日残差波动的倒数分配，单票不超过等权的 1.8 倍。\n"
        "卖出：总仓降到 0、名单掉出、或相对成交价下跌 7.5% / 上涨 25% 时，下一交易日卖出。"
        "已平仓且复权价比选股日收盘低过 6% 的名字，本相位内不再买回。"
    )
    execution_rules = (
        "信号在 T 日收盘形成，T+1 以开盘或 VWAP 成交；涨停不买、跌停不卖、停牌跳过。"
        "主板高开超过 9%、创业板或科创板超过 18% 放弃新买。每只股票固定止损 7.5%、止盈 25%。"
        "名单和总仓都在每 5 个交易日的相位上重算。熊市和停滞彩票行情留在现金。"
    )
    math_derivation = (
        "P=close*adj_factor; Q=open*adj_factor; "
        "MOM_skip=P_{t-5}/P_{t-65}-1; MOM_int=P_{t-10}/P_{t-125}-1; "
        "ECHO=0.55*MOM_skip+0.45*MOM_int "
        "(Novy-Marx 2012 JFE, skipping the 5-10 day A-share reversal); "
        "ID=sign(ECHO)*(%neg-%pos) on daily adjusted returns from t-64 through t-5 "
        "(Da, Gurun & Warachka 2014 RFS); "
        "eligible only if ECHO>0, MOM_skip>0, MOM_int>0, P_t/P_{t-60}-1>0 and ID<0 "
        "(positive-trend-conditioned FIP); "
        "MAX5=mean of the 5 largest daily returns over t-19..t "
        "(Bali, Cakici & Whitelaw 2011 JFE); "
        "r_id=P/Q-1; q=fraction of positive r_id over 20 sessions; "
        "Amihud=mean(|r|/(amount_ccy/1e6)) over 20 sessions, keep names at or below the 90th percentile; "
        "sigma20=std of 20 daily adjusted returns; "
        "IVOL=OLS residual std versus the cross-sectional mean return over 20 sessions; "
        "z=clip((x-median)/(1.4826*MAD), -3, 3); "
        "S=0.32*z(-ID)+0.40*z(ECHO)+0.10*z(ECHO/sigma20)+0.10*z(-MAX5)+0.08*z(q); "
        "stall gate: if median MAX5 of the top 10 ECHO names > 0.085 and "
        "median 2-day liquid return < -0.008 then E=0; "
        "B=mean(P>MA60), m20=median(P/P_{t-20}-1), m5=median(P/P_{t-5}-1); "
        "if B<0.55 or m20<0.020 or m5<0 then E=0 else "
        "score=0.45*clip((B-0.55)/0.25,0,1)+0.55*clip((m20-0.020)/0.040,0,1), "
        "E=clip(0.15+0.80*min(1,0.55+0.45*score), 0.15, min(gross,0.95)); "
        "weights proportional to 1/IVOL, each capped at 1.8/N, sum to E; "
        "stop_loss_pct=0.075, take_profit_pct=0.25."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._panel = _Panel()

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 10,
            "gross": 0.95,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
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
        if t < _MOM_INT_FAR:
            return []

        breadth, trend20, fast5, med2, _tradable = _regime(self._panel, t)
        gross = float(self.params.get("gross", 0.95))
        exposure = _exposure(breadth, trend20, fast5, gross)
        if exposure <= 1e-8:
            return []

        reb_t = t - (t % _REB_STRIDE)
        top_n = max(int(self.params.get("top_n", 10)), 1)
        chosen, pack = _select(self._panel, reb_t, top_n, med2)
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

        ivol = np.array([float(pack["ivol"][pos]) for pos in alive], dtype=np.float64)
        shares = _inverse_vol_weights(ivol)
        targets: list[TargetAllocation] = []
        for slot, pos in enumerate(alive):
            sid = int(chosen[pos])
            board = self._panel.boards[sid] if sid < len(self._panel.boards) else ""
            guard = _GUARD_GROWTH if board in _GROWTH_BOARDS else _GUARD_MAIN
            weight = float(exposure * shares[slot])
            mom_v = float(pack["mom"][pos])
            skip_v = float(pack["mom_skip"][pos])
            int_v = float(pack["mom_int"][pos])
            id_v = float(pack["info_disc"][pos])
            max5_v = float(pack["max5"][pos])
            ivol_v = float(pack["ivol"][pos])
            persist_v = float(pack["persist"][pos])
            amihud_v = float(pack["amihud"][pos])
            score_v = float(pack["score"][pos])
            targets.append(
                TargetAllocation(
                    symbol=self._panel.symbols[sid],
                    target_weight=weight,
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
                        "max5": max5_v,
                        "ivol": ivol_v,
                        "persist": persist_v,
                        "amihud": amihud_v,
                        "breadth": float(breadth),
                        "trend20": float(trend20),
                        "fast5": float(fast5),
                        "med2": float(med2),
                        "exposure": float(exposure),
                    },
                    rationale=(
                        f"回声动量 {mom_v:.1%}（5至65日 {skip_v:.1%}，10至125日 {int_v:.1%}），"
                        f"信息离散度 {id_v:.2f}，MAX5 {max5_v:.1%}，日内正收益占比 {persist_v:.0%}，"
                        f"残差波动 {ivol_v:.2%}。宽度 {breadth:.0%}，总仓 {exposure:.0%}。"
                    ),
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets


STRATEGY_CLASS = V5R2StockFipMax5Strategy

__all__ = ["STRATEGY_CLASS", "V5R2StockFipMax5Strategy"]
