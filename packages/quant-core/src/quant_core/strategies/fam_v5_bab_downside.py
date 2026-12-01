"""Frazzini-Pedersen BAB with Ang-Chen-Xing downside beta, on A-shares.

Signals use only rows with trade_date <= as_of_date. Adjusted prices are
close * adj_factor. Targets fill on the next session. Names and equity exposure both refresh every 15 sessions. Exposure uses
causal breadth, trend, and the sleeve's own realized variance, and is held
constant between rebalances so the cash throttle does not trade every day.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_BETA_WIN = 60
_MA = 60
_VOL = 20
_REV = 5
_REV_MED = 20
_MOM = 60
_STRIDE = 15
_MIN_BETA = 40
_MIN_DOWN = 12
_MIN_NAMES = 12
_LIQ_MIN = 80_000_000.0
_EXPO_MIN = 0.20
_EXPO_MAX = 0.95
_GUARD_MAIN = 0.095
_GUARD_GROWTH = 0.19
_LIMIT_PAD = 0.995
_NAME_CAP = 0.06
_SHRINK = 0.6
_PRIOR = 1.0

_DEGENERATE = frozenset(
    {
        "",
        "未分类",
        "未分类行业",
        "Unclassified",
        "UNCLASSIFIED",
        "Unknown",
        "UNKNOWN",
        "SINA_UNCLASS",
        "None",
        "nan",
    }
)
_GROWTH = frozenset({"STAR", "CHINEXT"})

# Rank weights. The 5-day reversal carries the in-sample rank IC; the other
# legs are deliberately light so they tilt the book without rotating it away
# from that reversal. Downside-beta weight rises with the bear score.
_W_REV = 0.90
_W_VOL = 0.04
_W_SKEW = 0.03
_W_MED = 0.03
_W_BDN = 0.00
_W_BDN_BEAR = 0.08


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _sigmoid(value: float) -> float:
    z = float(np.clip(value, -20.0, 20.0))
    return float(1.0 / (1.0 + np.exp(-z)))


def _robust_z(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    out = np.zeros(values.shape[0], dtype=np.float64)
    if int(mask.sum()) < 30:
        return out
    sample = values[mask]
    center = float(np.median(sample))
    scale = 1.4826 * float(np.median(np.abs(sample - center)))
    if not np.isfinite(scale) or scale < 1e-8:
        scale = float(np.std(sample))
    if not np.isfinite(scale) or scale < 1e-8:
        return out
    out[mask] = np.clip((sample - center) / scale, -3.0, 3.0)
    return out


def _industry_key(label: object) -> str:
    text = str(label or "").strip()
    if text in _DEGENERATE:
        return ""
    return text


class _Panel:
    """Causal stock grid. Columns after the signal date are never read."""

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
        self.industries: list[str] = []
        self.adj = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.ret = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.amt = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.close = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.up = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.vol = np.full((self.cap_s, self.cap_t), np.nan, dtype=np.float64)
        self.mkt = np.full(self.cap_t, np.nan, dtype=np.float64)
        self.st = np.zeros((self.cap_s, self.cap_t), dtype=bool)
        self.sus = np.zeros((self.cap_s, self.cap_t), dtype=bool)

    def _grow_s(self, need: int) -> None:
        if need <= self.cap_s:
            return
        new_cap = max(need, self.cap_s * 2)

        def widen(grid: np.ndarray, fill: float) -> np.ndarray:
            out = np.full((new_cap, self.cap_t), fill, dtype=grid.dtype)
            out[: self.cap_s, : self.n_t] = grid[: self.cap_s, : self.n_t]
            return out

        self.adj = widen(self.adj, np.nan)
        self.ret = widen(self.ret, np.nan)
        self.amt = widen(self.amt, np.nan)
        self.close = widen(self.close, np.nan)
        self.up = widen(self.up, np.nan)
        self.vol = widen(self.vol, np.nan)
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

        def lengthen(grid: np.ndarray, fill: float) -> np.ndarray:
            out = np.full((self.cap_s, new_cap), fill, dtype=grid.dtype)
            out[: self.n_s, : self.cap_t] = grid[: self.n_s, : self.cap_t]
            return out

        self.adj = lengthen(self.adj, np.nan)
        self.ret = lengthen(self.ret, np.nan)
        self.amt = lengthen(self.amt, np.nan)
        self.close = lengthen(self.close, np.nan)
        self.up = lengthen(self.up, np.nan)
        self.vol = lengthen(self.vol, np.nan)
        mkt = np.full(new_cap, np.nan, dtype=np.float64)
        mkt[: self.n_t] = self.mkt[: self.n_t]
        self.mkt = mkt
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
        self.industries.append("")
        return idx

    def index_of(self, as_of: date) -> int:
        if not self.dates:
            return -1
        found = self.date_i.get(as_of)
        if found is not None:
            return found
        lo, hi, ans = 0, len(self.dates) - 1, -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if self.dates[mid] <= as_of:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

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
            "adj_factor",
            "amount_ccy",
            "volume_shares",
            "up_limit",
            "is_st",
            "is_suspended",
        ]
        for optional in ("board", "industry_l1"):
            if optional in frame.columns:
                cols.append(optional)
        part = frame.select(cols)
        symbols = part["symbol"].to_list()
        raw_dates = part["trade_date"].to_list()
        close = part["close"].to_numpy()
        factor = part["adj_factor"].to_numpy()
        amount = part["amount_ccy"].to_numpy()
        volume = part["volume_shares"].to_numpy()
        up_limit = part["up_limit"].to_numpy()
        is_st = part["is_st"].to_list()
        is_sus = part["is_suspended"].to_list()
        boards = part["board"].to_list() if "board" in part.columns else [""] * len(symbols)
        industries = part["industry_l1"].to_list() if "industry_l1" in part.columns else [""] * len(symbols)

        pending: dict[date, int] = {}
        for raw_dt in raw_dates:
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

        n_rows = len(symbols)
        sid = np.empty(n_rows, dtype=np.int32)
        did = np.empty(n_rows, dtype=np.int32)
        for row in range(n_rows):
            day = _as_date(raw_dates[row])
            col = self.date_i.get(day)
            if col is None:
                sid[row] = -1
                did[row] = -1
                continue
            symbol_id = self._symbol(str(symbols[row]))
            sid[row] = symbol_id
            did[row] = col
            board = str(boards[row] or "")
            industry = _industry_key(industries[row])
            if board:
                self.boards[symbol_id] = board
            if industry:
                self.industries[symbol_id] = industry
        valid = sid >= 0
        sid = sid[valid]
        did = did[valid]
        close_v = close[valid].astype(np.float64, copy=False)
        factor_v = factor[valid].astype(np.float64, copy=False)
        amount_v = amount[valid].astype(np.float64, copy=False)
        volume_v = volume[valid].astype(np.float64, copy=False)
        up_v = up_limit[valid].astype(np.float64, copy=False)
        adj = np.where((factor_v > 0) & np.isfinite(factor_v) & np.isfinite(close_v), close_v * factor_v, np.nan)
        self.adj[sid, did] = adj
        self.close[sid, did] = np.where(np.isfinite(close_v), close_v, np.nan)
        self.amt[sid, did] = np.where(np.isfinite(amount_v), amount_v, np.nan)
        self.vol[sid, did] = np.where(np.isfinite(volume_v), volume_v, np.nan)
        self.up[sid, did] = np.where(np.isfinite(up_v), up_v, np.nan)
        st_flags = [bool(is_st[i]) if is_st[i] is not None else False for i in np.flatnonzero(valid)]
        sus_flags = [bool(is_sus[i]) if is_sus[i] is not None else False for i in np.flatnonzero(valid)]
        self.st[sid, did] = np.asarray(st_flags, dtype=bool)
        self.sus[sid, did] = np.asarray(sus_flags, dtype=bool)

        n = self.n_s
        for col in range(max(base, 1), self.n_t):
            prev = self.adj[:n, col - 1]
            cur = self.adj[:n, col]
            ok = np.isfinite(prev) & (prev > 0.0) & np.isfinite(cur) & (cur > 0.0)
            column = np.full(n, np.nan, dtype=np.float64)
            column[ok] = cur[ok] / prev[ok] - 1.0
            self.ret[:n, col] = column
            finite = np.isfinite(column)
            count = int(finite.sum())
            if count > 0:
                self.mkt[col] = float(column[finite].mean())


def _window_beta(ret_win: np.ndarray, mkt_win: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vasicek beta, shrunk downside beta, and raw upside beta. Shape (n,)."""
    n = ret_win.shape[0]
    mask = np.isfinite(ret_win) & np.isfinite(mkt_win)[None, :]
    count = mask.sum(axis=1)
    ret0 = np.where(mask, ret_win, 0.0)
    mkt0 = np.where(mask, mkt_win[None, :], 0.0)
    ok = count >= _MIN_BETA
    mean_r = np.divide(ret0.sum(axis=1), np.maximum(count, 1))
    mean_m = np.divide(mkt0.sum(axis=1), np.maximum(count, 1))
    var_m = np.divide((mkt0 * mkt0).sum(axis=1), np.maximum(count, 1)) - mean_m**2
    cov = np.divide((ret0 * mkt0).sum(axis=1), np.maximum(count, 1)) - mean_r * mean_m
    beta = np.full(n, np.nan, dtype=np.float64)
    good = ok & (var_m > 1e-10)
    beta[good] = np.clip(cov[good] / var_m[good], -1.0, 4.0)
    beta_fp = np.where(np.isfinite(beta), _SHRINK * beta + (1.0 - _SHRINK) * _PRIOR, np.nan)

    down = mask & (mkt_win[None, :] < 0.0)
    count_d = down.sum(axis=1)
    ret_d = np.where(down, ret_win, 0.0)
    mkt_d = np.where(down, mkt_win[None, :], 0.0)
    ok_d = count_d >= _MIN_DOWN
    mean_rd = np.divide(ret_d.sum(axis=1), np.maximum(count_d, 1))
    mean_md = np.divide(mkt_d.sum(axis=1), np.maximum(count_d, 1))
    var_d = np.divide((mkt_d * mkt_d).sum(axis=1), np.maximum(count_d, 1)) - mean_md**2
    cov_d = np.divide((ret_d * mkt_d).sum(axis=1), np.maximum(count_d, 1)) - mean_rd * mean_md
    beta_dn = np.full(n, np.nan, dtype=np.float64)
    good_d = ok_d & (var_d > 1e-12)
    beta_dn[good_d] = np.clip(cov_d[good_d] / var_d[good_d], -1.0, 4.0)
    reliab = count_d / (count_d + 30.0)
    beta_down = np.where(
        np.isfinite(beta_fp),
        np.where(good_d, reliab * beta_dn + (1.0 - reliab) * beta_fp, beta_fp),
        np.nan,
    )

    up = mask & (mkt_win[None, :] >= 0.0)
    count_u = up.sum(axis=1)
    ret_u = np.where(up, ret_win, 0.0)
    mkt_u = np.where(up, mkt_win[None, :], 0.0)
    ok_u = count_u >= _MIN_DOWN
    mean_ru = np.divide(ret_u.sum(axis=1), np.maximum(count_u, 1))
    mean_mu = np.divide(mkt_u.sum(axis=1), np.maximum(count_u, 1))
    var_u = np.divide((mkt_u * mkt_u).sum(axis=1), np.maximum(count_u, 1)) - mean_mu**2
    cov_u = np.divide((ret_u * mkt_u).sum(axis=1), np.maximum(count_u, 1)) - mean_ru * mean_mu
    beta_up = np.full(n, np.nan, dtype=np.float64)
    good_u = ok_u & (var_u > 1e-12)
    beta_up[good_u] = np.clip(cov_u[good_u] / var_u[good_u], -1.0, 4.0)
    return beta_fp, beta_down, beta_up


def _moment_pair(ret_win: np.ndarray, mkt_win: np.ndarray, beta_fp: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """20-day vol, idiosyncratic skew, and Amihud, aligned to ``ret_win``'s last rows.

    ``ret_win`` is the 60-day beta window. Vol and Amihud use its last 20 columns.
    """
    n, width = ret_win.shape
    vol_src = ret_win[:, -_VOL:]
    finite = np.isfinite(vol_src)
    count = finite.sum(axis=1)
    total = np.where(finite, vol_src, 0.0).sum(axis=1)
    mean = np.divide(total, np.maximum(count, 1))
    var = np.divide(np.where(finite, vol_src**2, 0.0).sum(axis=1), np.maximum(count, 1)) - mean**2
    vol20 = np.full(n, np.nan, dtype=np.float64)
    ok = count >= 15
    vol20[ok] = np.sqrt(np.clip(var[ok], 0.0, None))

    usable = np.isfinite(ret_win) & np.isfinite(mkt_win)[None, :] & np.isfinite(beta_fp)[:, None]
    resid = np.where(usable, ret_win - beta_fp[:, None] * mkt_win[None, :], 0.0)
    count_e = usable.sum(axis=1)
    mean_e = np.divide(resid.sum(axis=1), np.maximum(count_e, 1))
    second = np.divide((resid * resid).sum(axis=1), np.maximum(count_e, 1))
    m2 = second - mean_e**2
    m3 = np.divide((resid**3).sum(axis=1), np.maximum(count_e, 1)) - 3.0 * mean_e * second + 2.0 * mean_e**3
    skew = np.full(n, np.nan, dtype=np.float64)
    good = (count_e >= _MIN_BETA) & (m2 > 1e-12)
    skew[good] = m3[good] / m2[good] ** 1.5
    return vol20, skew, count


def _lag_return(adj: np.ndarray, t: int, lag: int) -> np.ndarray:
    out = np.full(adj.shape[0], np.nan, dtype=np.float64)
    if t < lag:
        return out
    prev = adj[:, t - lag]
    cur = adj[:, t]
    ok = np.isfinite(prev) & (prev > 0.0) & np.isfinite(cur) & (cur > 0.0)
    out[ok] = cur[ok] / prev[ok] - 1.0
    return out


def _regime(panel: _Panel, t: int) -> dict[str, float]:
    empty = {
        "breadth": 0.0,
        "trend": 0.0,
        "ret10": 0.0,
        "vol_ann": 0.16,
        "p_bear": 1.0,
        "regime": _EXPO_MIN,
    }
    if t < _MA - 1 or t < 1:
        return empty
    n = panel.n_s
    px = panel.adj[:n, t - _MA + 1 : t + 1]
    finite = np.isfinite(px)
    count = finite.sum(axis=1)
    ma = np.divide(np.where(finite, px, 0.0).sum(axis=1), np.maximum(count, 1))
    last = panel.adj[:n, t]
    base = (count >= 50) & np.isfinite(last) & (~panel.sus[:n, t]) & (~panel.st[:n, t])
    if int(base.sum()) < 30:
        return empty
    breadth = float(np.mean(last[base] > ma[base]))
    mkt = panel.mkt[: t + 1]
    level = np.cumprod(1.0 + np.where(np.isfinite(mkt), mkt, 0.0))
    alpha = 2.0 / 61.0
    ema = float(level[0])
    for value in level:
        ema = alpha * float(value) + (1.0 - alpha) * ema
    trend = float(level[-1] / ema - 1.0) if ema > 0 else 0.0
    ret10 = float(np.nansum(mkt[max(0, t - 9) : t + 1]))
    tail = mkt[max(0, t - _VOL + 1) : t + 1]
    tail = tail[np.isfinite(tail)]
    vol_ann = float(np.std(tail, ddof=1) * np.sqrt(252.0)) if tail.size >= 15 else 0.16
    bear = _sigmoid((0.45 - breadth) / 0.033) * _sigmoid((-trend) / 0.0052)
    crash = _sigmoid((-ret10 - 0.045) / 0.018)
    vol_hit = _sigmoid((vol_ann - 0.30) / 0.05) * _sigmoid((-ret10) / 0.02)
    risk = max(bear, 0.85 * crash, 0.55 * vol_hit)
    regime = float(np.clip(_EXPO_MIN + (_EXPO_MAX - _EXPO_MIN) * (1.0 - min(risk, 1.0)), _EXPO_MIN, _EXPO_MAX))
    return {
        "breadth": breadth,
        "trend": trend,
        "ret10": ret10,
        "vol_ann": vol_ann,
        "p_bear": float(bear),
        "regime": regime,
    }


def _features(panel: _Panel, t: int) -> dict[str, np.ndarray] | None:
    if t < _BETA_WIN:
        return None
    n = panel.n_s
    ret_win = panel.ret[:n, t - _BETA_WIN + 1 : t + 1]
    mkt_win = panel.mkt[t - _BETA_WIN + 1 : t + 1]
    if ret_win.shape[1] < _BETA_WIN or not np.isfinite(mkt_win).any():
        return None
    beta_fp, beta_down, beta_up = _window_beta(ret_win, mkt_win)
    vol20, skew, _count = _moment_pair(ret_win, mkt_win, beta_fp)
    amt = panel.amt[:n, t - _VOL + 1 : t + 1]
    amt_finite = np.isfinite(amt)
    adv = np.divide(np.where(amt_finite, amt, 0.0).sum(axis=1), np.maximum(amt_finite.sum(axis=1), 1))
    adv = np.where(amt_finite.sum(axis=1) >= 15, adv, np.nan)
    ret_abs = np.abs(ret_win[:, -_VOL:])
    liq = np.where(
        np.isfinite(ret_abs) & amt_finite,
        ret_abs / np.clip(amt / 1e8, 1e-4, None),
        np.nan,
    )
    liq_n = np.isfinite(liq).sum(axis=1)
    amihud = np.divide(np.where(np.isfinite(liq), liq, 0.0).sum(axis=1), np.maximum(liq_n, 1))
    amihud = np.where(liq_n >= 15, amihud, np.nan)
    return {
        "beta_fp": beta_fp,
        "beta_down": beta_down,
        "beta_up": beta_up,
        "vol20": vol20,
        "skew": skew,
        "adv": adv,
        "amihud": amihud,
        "ret5": _lag_return(panel.adj[:n], t, _REV),
        "ret20": _lag_return(panel.adj[:n], t, _REV_MED),
        "ret60": _lag_return(panel.adj[:n], t, _MOM),
    }


def _sleeve_vol(panel: _Panel, names: np.ndarray, t: int) -> float:
    if names.size == 0 or t < _VOL:
        return 0.16
    block = panel.ret[names, t - _VOL + 1 : t + 1]
    finite = np.isfinite(block)
    count = finite.sum(axis=0)
    day = np.divide(np.where(finite, block, 0.0).sum(axis=0), np.maximum(count, 1))
    day = day[count > 0]
    if day.size < 10:
        return 0.16
    return float(np.std(day, ddof=1) * np.sqrt(252.0))


class V5BabDownsideStrategy(CausalStrategy):
    """Low-downside-beta A-share book with a causal cash throttle."""

    strategy_id = "strat_v5_06_bab_downside"
    name = "A股低下行贝塔与反转稳定"
    family = "v5_bab_downside"
    description = (
        "在流动性合格的 A 股上，用 Frazzini-Pedersen 收缩贝塔和 Ang-Chen-Xing 下行贝塔"
        "度量下跌弹性，再叠加低 20 日波动、温和的 5 日与 20 日反转以及特质偏度。"
        "市场趋势为负且 60 日宽度低于 0.40 时，股票总仓平滑降到约 20% 现金附近。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "15D"
    indicator_summary = (
        "买入：T 日收盘出信号，T+1 开盘或 VWAP 成交。只使用 asset_type=STOCK，"
        "剔除 ST、停牌、无量、收盘已触及涨停（close >= up_limit*0.995）、"
        "近 20 日平均成交额低于 8000 万的名字。\n"
        "买入：复权价 P=close*adj_factor，个股收益 r=P_t/P_{t-1}-1。"
        "市场收益 r_m 为当日有复权收益的股票等权平均。\n"
        "买入：60 日原始贝塔 beta_raw=Cov(r,r_m)/Var(r_m)，"
        "Frazzini-Pedersen 收缩 beta_FP=0.6*beta_raw+0.4。"
        "下行贝塔 beta_down=Cov(r,r_m|r_m<0)/Var(r_m|r_m<0)，"
        "再按 q=n_down/(n_down+30) 向 beta_FP 收缩。"
        "特质偏度是 r-beta_FP*r_m 在同一 60 日窗口的三阶标准矩。\n"
        "买入：得分 S=0.90*z(-R5)+0.04*z(-vol20)+0.03*z(-skew)+0.03*z(-R20)"
        "+0.08*p_bear*z(-beta_down)。z 为截面中位数/MAD 并截断 ±3。"
        "R5、R20 为 5 日和 20 日复权收益，vol20 为 20 日收益标准差。"
        "p_bear 在市场趋势为负且宽度走弱时接近 1，此时低下行贝塔才会进入排序。"
        "5 日跌幅超过 35% 的名字不进候选。\n"
        "买入：名单每 15 个交易日按上式重选约 32 只，等权。单行业绝对权重不超过 15%；"
        "样本内行业标签均为「未分类」，该标签不计入行业上限。\n"
        "仓位：股票总仓 E=min(E_regime, target_vol/sigma_sleeve)，并限制在 [0.20, 0.95]。"
        "E_regime 由等权指数相对 EMA60 的趋势、站上 MA60 的股票占比、10 日市场收益和 20 日市场波动决定。"
        "趋势<0 且宽度<0.40 时 E_regime 落到 0.20 附近，其余为现金。"
        "名单和总仓都在固定的 15 个交易日网格上更新，两次调仓之间保持不变。\n"
        "卖出：名字掉出 15 日名单、总仓下降、或变为 ST、停牌、无量、20 日成交额不足。"
        "跌停卖单由执行引擎顺延。主板高开超过 9.5%、创业板或科创板超过 19% 的新买放弃。"
    )
    execution_rules = (
        "信号在 T 日收盘形成，T+1 以开盘或 VWAP 成交；涨停不买、跌停不卖、停牌跳过。"
        "不设单票止损止盈，回撤控制来自总仓而不是个股砍仓。"
        "名单和总仓每 15 个交易日一起更新；两次调仓之间不因为宽度或波动的日度跳动而换仓。"
    )
    math_derivation = (
        "P=close*adj_factor; r_t=P_t/P_{t-1}-1; r_m,t=mean_i(r_{i,t}) over stocks with a finite adjusted return; "
        "beta_raw=Cov_60(r,r_m)/Var_60(r_m); beta_FP=0.6*beta_raw+0.4*1 "
        "(Frazzini & Pedersen 2014 JFE, Vasicek shrinkage toward 1); "
        "beta_down_raw=Cov(r,r_m|r_m<0)/Var(r_m|r_m<0) on the same 60 sessions "
        "(Ang, Chen & Xing 2006 RFS); q=n_down/(n_down+30); "
        "beta_down=q*beta_down_raw+(1-q)*beta_FP when n_down>=12, else beta_FP; "
        "beta_up uses r_m>=0 the same way; "
        "epsilon=r-beta_FP*r_m; skew=m3(epsilon)/m2(epsilon)^(3/2); "
        "vol20=stdev_20(r); R5=P_t/P_{t-5}-1; R20=P_t/P_{t-20}-1; "
        "Amihud_20=mean(|r|/(amount/1e8)); ADV20=mean(amount); "
        "I_t=prod(1+r_m); trend=I_t/EMA_60(I)-1; "
        "B60=mean(P>MA60) on non-ST, non-suspended names; "
        "p_bear=sigmoid((0.45-B60)/0.033)*sigmoid((-trend)/0.0052); "
        "crash=sigmoid((-sum_10(r_m)-0.045)/0.018); "
        "vol_hit=sigmoid((ann_vol20(r_m)-0.30)/0.05)*sigmoid((-sum_10(r_m))/0.02); "
        "E_regime=clip(0.20+0.75*(1-max(p_bear,0.85*crash,0.55*vol_hit)),0.20,0.95); "
        "sigma_sleeve=ann_stdev of the equal-weight 20-day return of the selected names; "
        "E=clip(min(E_regime, target_vol/sigma_sleeve),0.20,0.95); "
        "z=clip((x-median)/(1.4826*MAD),-3,3); "
        "S=0.90*z(-R5)+0.04*z(-vol20)+0.03*z(-skew)+0.03*z(-R20)+0.08*p_bear*z(-beta_down); "
        "refresh every 15 sessions; equal-weight the top names inside E; "
        "industry absolute weight <=0.15 when the industry tag is informative."
    )

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._panel = _Panel()

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 32,
            "target_vol": 0.10,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        # 15-session phase anchored at the backtest's first session.
        # A 5-session refresh replaces almost the whole reversal book and the
        # round-trip cost consumes the premium. Daily exposure updates do the same.
        return idx % _STRIDE == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty() or "symbol" not in hist.columns:
            return []
        if hist["trade_date"].dtype != pl.Date:
            hist = hist.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
        self._panel.ingest(hist)
        t = self._panel.index_of(_as_date(as_of_date))
        if t < _BETA_WIN:
            return []
        regime = _regime(self._panel, t)
        slot = t - (t % _STRIDE)
        if slot < _BETA_WIN:
            slot = t
        feat = _features(self._panel, slot)
        if feat is None:
            return []

        n = self._panel.n_s
        close = self._panel.close[:n, slot]
        up = self._panel.up[:n, slot]
        volume = self._panel.vol[:n, slot]
        locked = np.isfinite(up) & (up > 0) & np.isfinite(close) & (close >= up * _LIMIT_PAD)
        tradable = (
            (~self._panel.st[:n, slot])
            & (~self._panel.sus[:n, slot])
            & np.isfinite(volume)
            & (volume > 0)
            & np.isfinite(close)
            & np.isfinite(up)
            & (up > 0)
            & (~locked)
            & np.isfinite(feat["adv"])
            & (feat["adv"] >= _LIQ_MIN)
            & np.isfinite(feat["beta_fp"])
            & np.isfinite(feat["beta_down"])
            & np.isfinite(feat["vol20"])
            & (feat["vol20"] > 1e-6)
            & np.isfinite(feat["ret5"])
            & (feat["ret5"] > -0.35)
            & np.isfinite(feat["skew"])
            & np.isfinite(feat["ret20"])
        )
        if int(tradable.sum()) < _MIN_NAMES:
            return []

        p_bear = float(regime["p_bear"])
        z_rev = _robust_z(-feat["ret5"], tradable)
        z_vol = _robust_z(-feat["vol20"], tradable)
        z_skew = _robust_z(-feat["skew"], tradable)
        z_med = _robust_z(-feat["ret20"], tradable)
        z_bdn = _robust_z(-feat["beta_down"], tradable)
        w_bdn = _W_BDN + _W_BDN_BEAR * p_bear
        score = np.full(n, -np.inf, dtype=np.float64)
        score[tradable] = (
            _W_REV * z_rev[tradable]
            + _W_VOL * z_vol[tradable]
            + _W_SKEW * z_skew[tradable]
            + _W_MED * z_med[tradable]
            + w_bdn * z_bdn[tradable]
        )

        params = self.params
        top_n = int(np.clip(int(params.get("top_n", 32)), 25, 40))
        target_vol = float(np.clip(float(params.get("target_vol", 0.10)), 0.06, 0.16))
        order = np.lexsort((np.array(self._panel.symbols[:n]), -score))
        picked = [int(idx) for idx in order if np.isfinite(score[idx]) and score[idx] > -1e8][:top_n]
        if len(picked) < _MIN_NAMES:
            return []
        names = np.asarray(picked, dtype=np.int64)
        sleeve_vol = _sleeve_vol(self._panel, names, t)
        vol_cap = float(np.clip(target_vol / max(sleeve_vol, 0.03), _EXPO_MIN, _EXPO_MAX))
        exposure = float(np.clip(min(regime["regime"], vol_cap), _EXPO_MIN, _EXPO_MAX))

        industry_cap = 0.15
        each = exposure / float(len(names))
        max_per = max(1, int(np.floor(industry_cap / max(each, 1e-6) + 1e-9)))
        chosen: list[int] = []
        used: dict[str, int] = {}
        for idx in names.tolist():
            key = self._panel.industries[idx] if idx < len(self._panel.industries) else ""
            if key and used.get(key, 0) >= max_per:
                continue
            chosen.append(idx)
            if key:
                used[key] = used.get(key, 0) + 1
        if len(chosen) < _MIN_NAMES:
            return []
        each = exposure / float(len(chosen))
        each = min(each, _NAME_CAP)
        targets: list[TargetAllocation] = []
        for idx in chosen:
            board = self._panel.boards[idx] if idx < len(self._panel.boards) else ""
            guard = _GUARD_GROWTH if board in _GROWTH else _GUARD_MAIN
            symbol = self._panel.symbols[idx]
            beta_fp = float(feat["beta_fp"][idx])
            beta_down = float(feat["beta_down"][idx])
            beta_up = float(feat["beta_up"][idx]) if np.isfinite(feat["beta_up"][idx]) else beta_fp
            vol20 = float(feat["vol20"][idx])
            ret5 = float(feat["ret5"][idx])
            ret20 = float(feat["ret20"][idx])
            skew = float(feat["skew"][idx])
            amihud = float(feat["amihud"][idx]) if np.isfinite(feat["amihud"][idx]) else 0.0
            adv = float(feat["adv"][idx])
            row_score = float(score[idx])
            targets.append(
                TargetAllocation(
                    symbol=symbol,
                    target_weight=float(each),
                    asset_type="STOCK",
                    score=row_score,
                    limit_guard_pct=guard,
                    indicators={
                        "beta_fp": beta_fp,
                        "beta_down": beta_down,
                        "beta_up": beta_up,
                        "vol20": vol20,
                        "ret5": ret5,
                        "ret20": ret20,
                        "idio_skew": skew,
                        "amihud20": amihud,
                        "adv20": adv,
                        "breadth60": float(regime["breadth"]),
                        "trend": float(regime["trend"]),
                        "ret10": float(regime["ret10"]),
                        "mkt_vol_ann": float(regime["vol_ann"]),
                        "p_bear": p_bear,
                        "sleeve_vol": float(sleeve_vol),
                        "exposure": exposure,
                    },
                    rationale=(
                        f"5日收益{ret5:.1%}、20日收益{ret20:.1%}，20日波动{vol20:.2%}，"
                        f"收缩贝塔{beta_fp:.2f}，下行贝塔{beta_down:.2f}，特质偏度{skew:.2f}。"
                        f"宽度{regime['breadth']:.0%}，趋势{regime['trend']:.1%}，"
                        f"熊市分数{p_bear:.2f}，股票总仓{exposure:.0%}。"
                    ),
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets


STRATEGY_CLASS = V5BabDownsideStrategy

__all__ = ["STRATEGY_CLASS", "V5BabDownsideStrategy"]
