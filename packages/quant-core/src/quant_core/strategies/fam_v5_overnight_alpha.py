"""A-share overnight/intraday tug-of-war with low residual volatility.

Lou, Polk & Skouras (2019, JFE) split the close-to-close return into an
overnight gap and an intraday session. Qiao & Dam (2020) show that China's
T+1 rule flips the US pattern: the average overnight gap is negative and the
intraday session carries the premium. On this in-sample panel the 10-day
open-to-open rank correlation confirms the same sign — cumulative intraday
returns mean-revert, cumulative overnight returns do not — so the book is
long the tug-of-war spread (overnight minus intraday), not the reverse.

Ang, Hodrick, Xing & Zhang (2006, JF) supply the low idiosyncratic-volatility
leg. Amihud (2002) illiquidity changes sign between the bull and the
2024-05..09 bear on this sample, so liquidity quality enters as a hard
20-day amount floor plus a penalty on amount instability, and the Amihud
ratio is kept as a recorded diagnostic.

Signals use only rows with ``trade_date <= as_of_date``. The feature grid is
the last ``_CALENDAR_LOOKBACK`` calendar days, which covers every finite
lookback below. Targets fill on the next open. Windows, score weights, the
10-session cadence and the regime thresholds are module constants.
Qualification perturbs only ``top_n`` and ``gross_cap``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_CADENCE = 10
_TOW = 40
_TOW_FAST = 20
_VOL = 20
_MA = 60
_TREND = 60
_CALENDAR_LOOKBACK = 230
_MIN_NAMES = 12
_LIQ_MIN = 80_000_000.0
_BOND_LIQ_MIN = 30_000_000.0
_BOND = "511360.SH"
_NAME_CAP = 0.06
_INDUSTRY_CAP = 0.15
_GROSS_FLOOR = 0.40
_GROSS_CEILING = 0.98
_CASH_CAP = 0.96
_WINSOR = 0.06
_LIMIT_PAD = 0.995
_GUARD_MAIN = 0.09
_GUARD_GROWTH = 0.18
_GUARD_BOND = 0.03
_W_IVOL = 0.50
_W_CV = 0.30
_W_TOW = 0.20
_BREADTH_DEEP = 0.20
_BREADTH_TREND = 0.28
_TREND_CUT = -0.10
_RET10_CUT = -0.08
_VOL_ANN_CUT = 0.40
_THRUST_HOLD = 12
_DEEP_GROSS = 0.30
_CRASH_GROSS = 0.35
_TREND_GROSS = 0.40
_VOL_GROSS = 0.45
_THRUST_FLOOR = 0.75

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

_COLS = [
    "symbol",
    "trade_date",
    "open",
    "close",
    "adj_factor",
    "amount_ccy",
    "volume_shares",
    "up_limit",
    "is_suspended",
    "is_st",
    "board",
    "industry_l1",
    "asset_type",
]


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _finite(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if np.isfinite(number) else default


def _industry_key(label: object) -> str:
    text = str(label or "").strip()
    if text in _DEGENERATE:
        return ""
    return text


def _robust_z(values: np.ndarray) -> np.ndarray:
    """Cross-sectional robust z-score, clipped to ±3. Non-finite inputs stay 0."""
    out = np.zeros(values.shape[0], dtype=np.float64)
    mask = np.isfinite(values)
    if int(mask.sum()) < 30:
        return out
    sample = values[mask]
    center = float(np.median(sample))
    mad = float(np.median(np.abs(sample - center)))
    scale = 1.4826 * mad
    if scale < 1e-8:
        scale = float(np.std(sample))
    if not np.isfinite(scale) or scale < 1e-8:
        return out
    out[mask] = np.clip((sample - center) / scale, -3.0, 3.0)
    return out


def _guard_for(board: object) -> float:
    if str(board or "") in {"STAR", "CHINEXT"}:
        return _GUARD_GROWTH
    return _GUARD_MAIN


def _equity_exposure(
    breadth: float,
    trend60: float,
    ret10: float,
    vol_ann: float,
    thrust: bool,
    gross: float,
) -> float:
    """Cut equity only in a deep breadth washout, a 60-day downtrend, or a fast crash.

    A 10-day advance-ratio thrust restores exposure so a policy reversal is not
    missed while the 60-day average is still catching up.
    """
    exposure = gross
    if np.isfinite(breadth) and breadth < _BREADTH_DEEP and not thrust:
        exposure = min(exposure, _DEEP_GROSS)
    if (
        np.isfinite(trend60)
        and trend60 < _TREND_CUT
        and np.isfinite(breadth)
        and breadth < _BREADTH_TREND
        and not thrust
    ):
        exposure = min(exposure, _TREND_GROSS)
    if np.isfinite(ret10) and ret10 < _RET10_CUT:
        exposure = min(exposure, _CRASH_GROSS)
    if (
        np.isfinite(vol_ann)
        and vol_ann > _VOL_ANN_CUT
        and np.isfinite(ret10)
        and ret10 < 0.0
        and not thrust
    ):
        exposure = min(exposure, _VOL_GROSS)
    if thrust:
        exposure = max(exposure, min(gross, _THRUST_FLOOR))
    return float(np.clip(exposure, 0.0, gross))


def _recent_sum(values: np.ndarray, window: int) -> float:
    if values.size < window:
        return np.nan
    segment = values[-window:]
    if int(np.isfinite(segment).sum()) < window - 2:
        return np.nan
    return float(np.nansum(segment))


def _thrust_flag(advance: np.ndarray) -> bool:
    ema = np.nan
    alpha = 2.0 / 11.0
    age = _THRUST_HOLD + 1
    history: list[float] = []
    active = False
    for value in advance:
        age += 1
        if np.isfinite(value):
            ema = value if not np.isfinite(ema) else alpha * float(value) + (1.0 - alpha) * ema
        history.append(ema)
        if len(history) >= 11 and np.isfinite(ema):
            window = np.asarray(history[-11:], dtype=np.float64)
            if ema > 0.615 and float(np.nanmin(window)) < 0.40:
                age = 0
        active = age <= _THRUST_HOLD
    return bool(active)


def _last_block(grid: np.ndarray, window: int) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(block, complete)`` for the last ``window`` columns."""
    if grid.shape[1] < window:
        empty = np.zeros((grid.shape[0], 0), dtype=np.float64)
        return empty, np.zeros(grid.shape[0], dtype=bool)
    block = grid[:, -window:]
    return block, np.isfinite(block).all(axis=1)


def _panel_snapshot(stocks: pl.DataFrame, gross: float) -> dict[str, Any] | None:
    """Last-session factors on a dense calendar grid. Only the signal day is returned."""
    if stocks.is_empty() or stocks.height < _MA + 5:
        return None
    frame = stocks.with_columns(
        (pl.col("symbol").rank("dense") - 1).cast(pl.Int32).alias("si"),
        (pl.col("trade_date").rank("dense") - 1).cast(pl.Int32).alias("di"),
    )
    si = frame.get_column("si").to_numpy()
    di = frame.get_column("di").to_numpy()
    n_s = int(si.max()) + 1
    n_t = int(di.max()) + 1
    if n_t <= _VOL + 2:
        return None

    close = frame.get_column("close").to_numpy().astype(np.float64, copy=False)
    opened = frame.get_column("open").to_numpy().astype(np.float64, copy=False)
    factor = frame.get_column("adj_factor").to_numpy().astype(np.float64, copy=False)
    amount = frame.get_column("amount_ccy").fill_null(0.0).to_numpy().astype(np.float64, copy=False)
    up_limit = frame.get_column("up_limit").fill_null(0.0).to_numpy().astype(np.float64, copy=False)
    price_ok = np.isfinite(close) & np.isfinite(opened) & np.isfinite(factor) & (close > 0) & (factor > 0)
    px = np.full((n_s, n_t), np.nan, dtype=np.float64)
    po = np.full((n_s, n_t), np.nan, dtype=np.float64)
    amt = np.full((n_s, n_t), np.nan, dtype=np.float64)
    locked = np.zeros((n_s, n_t), dtype=bool)
    if bool(price_ok.any()):
        px[si[price_ok], di[price_ok]] = close[price_ok] * factor[price_ok]
        open_ok = price_ok & np.isfinite(opened) & (opened > 0)
        po[si[open_ok], di[open_ok]] = opened[open_ok] * factor[open_ok]
    present = np.isfinite(close) & np.isfinite(amount)
    amt[si[present], di[present]] = amount[present]
    limit_row = (up_limit > 0) & np.isfinite(close) & (close >= up_limit * _LIMIT_PAD)
    if bool(limit_row.any()):
        locked[si[limit_row], di[limit_row]] = True

    prev = px[:, :-1]
    cur = px[:, 1:]
    opn = po[:, 1:]
    ret = np.full_like(cur, np.nan)
    r_on = np.full_like(cur, np.nan)
    r_id = np.full_like(cur, np.nan)
    both = np.isfinite(prev) & np.isfinite(cur) & (prev > 0) & (cur > 0)
    ret[both] = cur[both] / prev[both] - 1.0
    on_ok = np.isfinite(prev) & np.isfinite(opn) & (prev > 0) & (opn > 0)
    r_on[on_ok] = opn[on_ok] / prev[on_ok] - 1.0
    id_ok = np.isfinite(opn) & np.isfinite(cur) & (opn > 0) & (cur > 0)
    r_id[id_ok] = cur[id_ok] / opn[id_ok] - 1.0

    finite_ret = np.isfinite(ret)
    mkt = np.divide(
        np.where(finite_ret, ret, 0.0).sum(axis=0),
        finite_ret.sum(axis=0),
        out=np.full(ret.shape[1], np.nan),
        where=finite_ret.sum(axis=0) > 0,
    )
    advance = np.divide(
        ((ret > 0) & finite_ret).sum(axis=0),
        finite_ret.sum(axis=0),
        out=np.full(ret.shape[1], np.nan),
        where=finite_ret.sum(axis=0) > 0,
    )

    ret_block, ret_ok = _last_block(ret, _VOL)
    rv = np.full(n_s, np.nan)
    dvol = np.full(n_s, np.nan)
    rho = np.full(n_s, np.nan)
    if ret_block.shape[1] == _VOL and np.isfinite(mkt[-_VOL:]).all():
        rv[ret_ok] = ret_block[ret_ok].std(axis=1, ddof=1)
        downside = np.minimum(ret_block, 0.0)
        dvol[ret_ok] = np.sqrt(np.mean(downside[ret_ok] ** 2, axis=1))
        market = mkt[-_VOL:]
        centered_m = market - market.mean()
        scale_m = float(np.sqrt(np.sum(centered_m ** 2)))
        if scale_m > 1e-12 and bool(ret_ok.any()):
            centered_r = ret_block[ret_ok] - ret_block[ret_ok].mean(axis=1, keepdims=True)
            scale_r = np.sqrt(np.sum(centered_r ** 2, axis=1))
            good = scale_r > 1e-12
            corr = np.full(int(ret_ok.sum()), np.nan)
            corr[good] = np.sum(centered_r[good] * centered_m, axis=1) / (scale_r[good] * scale_m)
            rho[np.flatnonzero(ret_ok)] = corr
    ivol = np.full(n_s, np.nan)
    ivol_ok = np.isfinite(rv) & np.isfinite(rho) & (rv > 0)
    ivol[ivol_ok] = rv[ivol_ok] * np.sqrt((19.0 / 18.0) * np.clip(1.0 - rho[ivol_ok] ** 2, 0.0, 1.0))

    def _log_sum(series: np.ndarray, window: int) -> np.ndarray:
        logged = np.full_like(series, np.nan)
        ok = np.isfinite(series)
        logged[ok] = np.log1p(np.clip(series[ok], -_WINSOR, _WINSOR))
        block, complete = _last_block(logged, window)
        out = np.full(n_s, np.nan)
        if block.shape[1] == window:
            out[complete] = block[complete].sum(axis=1)
        return out

    on40 = _log_sum(r_on, _TOW)
    id40 = _log_sum(r_id, _TOW)
    on20 = _log_sum(r_on, _TOW_FAST)
    id20 = _log_sum(r_id, _TOW_FAST)
    tow40 = on40 - id40
    tow20 = on20 - id20

    amt_block, amt_ok = _last_block(amt, _VOL)
    amt20 = np.full(n_s, np.nan)
    amt_std = np.full(n_s, np.nan)
    if amt_block.shape[1] == _VOL:
        amt20[amt_ok] = amt_block[amt_ok].mean(axis=1)
        amt_std[amt_ok] = amt_block[amt_ok].std(axis=1, ddof=1)
    amt_cv = np.full(n_s, np.nan)
    cv_ok = np.isfinite(amt20) & (amt20 > 0) & np.isfinite(amt_std)
    amt_cv[cv_ok] = amt_std[cv_ok] / amt20[cv_ok]
    spike = np.full(n_s, np.nan)
    spike_ok = np.isfinite(amt[:, -1]) & np.isfinite(amt20) & (amt20 > 0)
    spike[spike_ok] = amt[spike_ok, -1] / amt20[spike_ok]

    amihud = np.full(n_s, np.nan)
    if ret_block.shape[1] == _VOL and amt_block.shape[1] == _VOL:
        both_ok = ret_ok & amt_ok
        if bool(both_ok.any()):
            denom = np.maximum(amt_block[both_ok] / 1e8, 1e-4)
            amihud[both_ok] = np.mean(np.abs(ret_block[both_ok]) / denom, axis=1)

    px_block, px_ok = _last_block(px, _MA)
    ma60 = np.full(n_s, np.nan)
    if px_block.shape[1] == _MA:
        ma60[px_ok] = px_block[px_ok].mean(axis=1)
    limn = locked[:, -_VOL:].sum(axis=1).astype(np.float64)

    vol_tail = mkt[-_VOL:]
    vol_ann = (
        float(np.nanstd(vol_tail, ddof=1) * np.sqrt(252.0))
        if int(np.isfinite(vol_tail).sum()) >= _VOL - 2
        else np.nan
    )
    breadth_num = np.isfinite(ma60) & np.isfinite(px[:, -1]) & (px[:, -1] > ma60)
    # Suspension is applied from the signal-day rows below; provisional breadth uses prices only.
    breadth_den = np.isfinite(ma60)
    last = frame.filter(pl.col("di") == n_t - 1)
    suspended = np.zeros(n_s, dtype=bool)
    if not last.is_empty():
        suspended[last.get_column("si").to_numpy()] = last.get_column("is_suspended").fill_null(False).to_numpy().astype(bool)
    alive = breadth_den & ~suspended
    breadth = float(breadth_num[alive].mean()) if int(alive.sum()) else np.nan
    regime = {
        "breadth": breadth,
        "trend60": _recent_sum(mkt, _TREND),
        "ret10": _recent_sum(mkt, 10),
        "vol_ann": vol_ann,
        "thrust": 1.0 if _thrust_flag(advance) else 0.0,
    }
    regime["exposure"] = _equity_exposure(
        float(regime["breadth"]) if np.isfinite(breadth) else np.nan,
        float(regime["trend60"]),
        float(regime["ret10"]),
        float(regime["vol_ann"]) if np.isfinite(vol_ann) else np.nan,
        regime["thrust"] >= 0.5,
        gross,
    )
    if last.is_empty():
        return None
    idx = last.get_column("si").to_numpy()
    industry_col = last.get_column("industry_l1").to_list() if "industry_l1" in last.columns else [""] * last.height
    return {
        "symbol": last.get_column("symbol").to_numpy(),
        "board": last.get_column("board").to_list() if "board" in last.columns else [""] * last.height,
        "industry": [_industry_key(item) for item in industry_col],
        "close": last.get_column("close").to_numpy().astype(np.float64),
        "up_limit": last.get_column("up_limit").fill_null(0.0).to_numpy().astype(np.float64),
        "volume": last.get_column("volume_shares").fill_null(0.0).to_numpy().astype(np.float64),
        "suspended": last.get_column("is_suspended").fill_null(False).to_numpy().astype(bool),
        "st": last.get_column("is_st").fill_null(True).to_numpy().astype(bool),
        "limit_up": locked[idx, -1],
        "limn": limn[idx],
        "ivol": ivol[idx],
        "tow40": tow40[idx],
        "tow20": tow20[idx],
        "rv": rv[idx],
        "cv": amt_cv[idx],
        "dvol": dvol[idx],
        "amihud": amihud[idx],
        "spike": spike[idx],
        "amt20": amt20[idx],
        "regime": regime,
    }


def _bond_amount(bond: pl.DataFrame) -> tuple[float, bool, float, float, float]:
    """Return ``(amt20, suspended, volume, close, up_limit)`` for the signal day."""
    if bond.is_empty():
        return 0.0, True, 0.0, 0.0, 0.0
    ordered = bond.sort("trade_date")
    amount = ordered.get_column("amount_ccy").fill_null(0.0).to_numpy().astype(np.float64)
    tail = amount[-_VOL:]
    amt20 = float(np.mean(tail)) if tail.size >= _VOL and np.isfinite(tail).all() else 0.0
    row = ordered.tail(1)
    return (
        amt20,
        bool(row.get_column("is_suspended").fill_null(False).item()),
        _finite(row.get_column("volume_shares").fill_null(0).item()),
        _finite(row.get_column("close").item()),
        _finite(row.get_column("up_limit").fill_null(0).item()) if "up_limit" in row.columns else 0.0,
    )


class V5OvernightIntradayStrategy(CausalStrategy):
    """Low-IVOL A-share book tilted to the overnight-versus-intraday tug of war."""

    strategy_id = "strat_v5_05_overnight_alpha"
    name = "隔夜日内拉锯与低特质波动"
    family = "fam_v5_overnight_alpha"
    description = (
        "在流动性合格的A股上做多隔夜累计相对日内累计的拉锯价差，并惩罚高特质波动和成交额躁动。"
        "20至35只股票按20日波动倒数加权，行业权重合计不超过15%。"
        "市场广度跌破60日均线、60日等权趋势转弱或出现急跌时降低股票仓位，剩余资金停在短融ETF或现金。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "10D"
    indicator_summary = """
买入：信号日收盘生成目标，下一交易日开盘成交。只使用 trade_date 小于等于信号日的复权价。
买入：复权价 P=close*adj_factor，开盘复权价 Q=open*adj_factor。隔夜 r_on=Q_t/P_{t-1}-1，日内 r_id=P_t/Q_t-1。
买入：隔夜和日内日收益在求和前截断到 ±6%，避免涨停开盘把拉锯价差打满。
买入：TOW40=Σ_40 ln(1+r_on)−Σ_40 ln(1+r_id)。样本内10日开盘到开盘秩相关为正相关，因此做多TOW，不做多日内累计。
买入：特质波动 IVOL20=σ20(r)*sqrt((19/18)*(1−ρ(r,mkt)^2))，mkt 为当日股票等权收益。Ang 等(2006)低特质波动在样本内秩相关为负。
买入：成交额稳定度 amt_cv=σ20(成交额)/均值20(成交额)，惩罚躁动。Amihud(2002)比率 |r|/(成交额/1e8) 只作诊断，因为牛熊符号相反。
买入：剔除 ST、停牌、无量、20日均成交额低于8000万、收盘价达到涨停价的99.5%、以及近20日涨停次数超过2次的股票。
买入：得分 S=0.50*z(−IVOL20)+0.30*z(−amt_cv)+0.20*z(TOW40)，z 为可交易截面的中位数/MAD稳健分数并截断到 ±3。
买入：取得分最高的约32只，已持仓且仍在缓冲名次内的优先保留。权重按 1/σ20 分配到权益仓位，单票不超过6%。
买入：真实行业标签下，同一行业权重合计不超过15%。本样本行业字段全部为未分类，上限不触发。
买入：权益总仓默认0.90。等权广度（收盘高于60日均线的比例）低于20%，或60日等权趋势弱于−10%且广度低于28%，或近10日等权跌幅超过8%时，把权益降到0.30至0.45。
买入：广度推力（10日平滑上涨家数从低于0.40升到0.615以上）之后的12个交易日，权益仓位恢复到不低于0.75，避免错过政策反转。
买入：权益之外、总仓不超过96%的部分买入短融ETF 511360.SH（20日均成交额不低于3000万且未停牌）；否则留现金。
卖出：十日调仓日排名掉出缓冲、变成ST、停牌、无量或20日均成交额不足8000万。不设个股止损。
""".strip()
    execution_rules = (
        "T日收盘出信号，T+1开盘成交。主板高开超过9%、创业板或科创板超过18%的买单放弃；"
        "短融ETF高开超过3%放弃。涨停不买，跌停卖单顺延。每10个交易日再平衡，单票权重上限6%，"
        "行业合计上限15%。熊市广度和急跌只降低股票仓位，不把组合杠杆到1以上。费用由审计回测统一计提。"
    )
    math_derivation = (
        "P=C*A, Q=O*A; r_on=Q_t/P_{t-1}-1; r_id=P_t/Q_t-1; "
        "r_on,r_id winsorized at ±0.06 before logs. "
        "TOW40=sum_{k=0..39} ln(1+r_on,t-k) - sum_{k=0..39} ln(1+r_id,t-k). "
        "m_t=mean_i(P_t/P_{t-1}-1); "
        "IVOL20=stdev_20(r)*sqrt((19/18)*(1-corr_20(r,m)^2)); "
        "amt_cv=stdev_20(Amt)/mean_20(Amt); "
        "ILLIQ20=mean_20(|r|/max(Amt/1e8,1e-4)) recorded, not scored "
        "(IS bull RankIC>0, IS bear RankIC<0). "
        "z=clip((x-median)/(1.4826*MAD),-3,3); "
        "S=0.50*z(-IVOL20)+0.30*z(-amt_cv)+0.20*z(TOW40). "
        "IS open-to-open 10D RankIC: TOW40=+0.029, id20=-0.023, IVOL20=-0.037. "
        "B60=mean 1{P>MA60}; G60=sum of 60 EW daily returns; "
        "E=gross unless B60<0.20 or (G60<-0.10 and B60<0.28) or 10D EW return<-0.08, "
        "with a 12-session breadth-thrust floor at min(gross,0.75). "
        "w_i ∝ 1/stdev_20(r), sum w = E, w_i<=0.06, real-industry sum<=0.15; "
        "residual up to 0.96-E parks in 511360.SH. "
        "Lou-Polk-Skouras 2019 JFE; Qiao-Dam 2020 JFM; Amihud 2002 JFM; Ang-Hodrick-Xing-Zhang 2006 JF."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 32,
            "gross_cap": 0.90,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        step = int(self.params.get("rebalance_every_n_days", _CADENCE))
        return idx % max(step, 1) == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty() or "symbol" not in hist.columns:
            return []
        as_of = _as_date(as_of_date)
        if hist["trade_date"].dtype != pl.Date:
            hist = hist.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
        cutoff = as_of - timedelta(days=_CALENDAR_LOOKBACK)
        keep = [name for name in _COLS if name in hist.columns]
        hist = hist.filter(pl.col("trade_date") >= cutoff).select(keep)
        if "asset_type" in hist.columns:
            bond = hist.filter(pl.col("symbol") == _BOND)
            stocks = hist.filter(pl.col("asset_type") == "STOCK")
        else:
            bond = hist.filter(pl.col("symbol") == _BOND)
            stocks = hist.filter(pl.col("symbol") != _BOND)
        if stocks.is_empty():
            return []

        params = self.params
        top_n = int(np.clip(int(params.get("top_n", 32)), 20, 35))
        gross = float(np.clip(float(params.get("gross_cap", 0.90)), _GROSS_FLOOR, _GROSS_CEILING))
        snap = _panel_snapshot(stocks, gross)
        if snap is None:
            return []
        regime = snap["regime"]
        exposure = float(regime["exposure"])
        targets = self._stock_targets(snap, exposure, gross, top_n, max(top_n // 2, 8), current_weights)
        equity = float(sum(item.target_weight for item in targets))
        amt20, suspended, volume, close, up_limit = _bond_amount(bond)
        locked = up_limit > 0 and close >= up_limit * _LIMIT_PAD
        bond_w = max(0.0, _CASH_CAP - equity)
        if suspended or volume <= 0 or amt20 < _BOND_LIQ_MIN or close <= 0 or locked:
            bond_w = 0.0
        if bond_w > 1e-4:
            targets.append(
                TargetAllocation(
                    symbol=_BOND,
                    target_weight=bond_w,
                    asset_type="ETF",
                    score=0.0,
                    limit_guard_pct=_GUARD_BOND,
                    indicators={
                        "breadth60": _finite(regime["breadth"]),
                        "trend60": _finite(regime["trend60"]),
                        "ret10": _finite(regime["ret10"]),
                        "vol_ann": _finite(regime["vol_ann"]),
                        "thrust": _finite(regime["thrust"]),
                        "exposure": exposure,
                        "equity": equity,
                        "bond_w": bond_w,
                    },
                    rationale=(
                        f"股票仓位{equity:.0%}，剩余停在短融ETF；"
                        f"广度{_finite(regime['breadth']):.0%}，60日趋势{_finite(regime['trend60']):.1%}"
                    ),
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets

    def _stock_targets(
        self,
        snap: dict[str, Any],
        exposure: float,
        gross: float,
        top_n: int,
        buffer: int,
        current_weights: dict[str, float] | None,
    ) -> list[TargetAllocation]:
        if exposure <= 0.02:
            return []
        symbol = snap["symbol"]
        ivol = snap["ivol"]
        tow = snap["tow40"]
        cv = snap["cv"]
        rv = snap["rv"]
        limit_up = snap["limit_up"].astype(bool)
        up_limit = snap["up_limit"]
        close = snap["close"]
        locked_px = (up_limit > 0) & np.isfinite(close) & (close >= up_limit * _LIMIT_PAD)
        eligible = (
            ~snap["st"]
            & ~snap["suspended"]
            & (snap["volume"] > 0)
            & np.isfinite(snap["amt20"])
            & (snap["amt20"] >= _LIQ_MIN)
            & ~limit_up
            & ~locked_px
            & (snap["limn"] <= 2)
            & np.isfinite(ivol)
            & (ivol > 1e-8)
            & np.isfinite(tow)
            & np.isfinite(cv)
            & np.isfinite(rv)
            & (rv > 1e-8)
        )
        if int(eligible.sum()) < _MIN_NAMES:
            return []
        symbol = symbol[eligible]
        ivol = ivol[eligible]
        tow = tow[eligible]
        cv = cv[eligible]
        rv = rv[eligible]
        tow20 = snap["tow20"][eligible]
        dvol = snap["dvol"][eligible]
        amihud = snap["amihud"][eligible]
        spike = snap["spike"][eligible]
        board = [snap["board"][i] for i in np.flatnonzero(eligible)]
        industry = [snap["industry"][i] for i in np.flatnonzero(eligible)]
        score = _W_IVOL * _robust_z(-ivol) + _W_CV * _robust_z(-cv) + _W_TOW * _robust_z(tow)
        good = np.isfinite(score)
        if int(good.sum()) < _MIN_NAMES:
            return []
        symbol = symbol[good]
        ivol = ivol[good]
        tow = tow[good]
        cv = cv[good]
        rv = rv[good]
        tow20 = tow20[good]
        dvol = dvol[good]
        amihud = amihud[good]
        spike = spike[good]
        score = score[good]
        board = [board[i] for i in np.flatnonzero(good)]
        industry = [industry[i] for i in np.flatnonzero(good)]

        order = np.lexsort((symbol.astype(str), -score))
        rank = np.empty(score.shape[0], dtype=np.int64)
        rank[order] = np.arange(1, score.shape[0] + 1)
        held = {
            str(name)
            for name, weight in (current_weights or {}).items()
            if isinstance(weight, (int, float)) and not isinstance(weight, bool) and float(weight) > 1e-4
        }
        chosen: list[int] = []
        for idx in order.tolist():
            if str(symbol[idx]) in held and int(rank[idx]) <= top_n + buffer:
                chosen.append(idx)
        for idx in order.tolist():
            if len(chosen) >= top_n:
                break
            if idx not in chosen:
                chosen.append(idx)
        chosen = chosen[:top_n]
        if len(chosen) < _MIN_NAMES:
            return []

        picked = np.asarray(chosen, dtype=np.int64)
        vol = np.maximum(rv[picked], 0.012)
        raw = 1.0 / vol
        raw = raw / float(raw.sum()) * exposure
        raw = np.minimum(raw, _NAME_CAP)
        groups: dict[str, list[int]] = {}
        for pos, idx in enumerate(picked.tolist()):
            key = industry[idx]
            if key:
                groups.setdefault(key, []).append(pos)
        for positions in groups.values():
            total = float(raw[positions].sum())
            if total > _INDUSTRY_CAP:
                raw[positions] *= _INDUSTRY_CAP / total

        thrust_flag = float(snap["regime"]["thrust"]) >= 0.5
        if exposure < gross - 1e-6 and not thrust_flag:
            reason = "熊市广度或急跌降仓，仅保留低特质波动且隔夜占优的股票"
        elif thrust_flag and exposure >= min(gross, _THRUST_FLOOR) - 1e-9:
            reason = "广度推力后恢复权益仓，持有低特质波动且隔夜相对日内占优的股票"
        else:
            reason = "低特质波动、成交额稳定，40日隔夜累计高于日内累计"
        regime = snap["regime"]
        out: list[TargetAllocation] = []
        for pos, idx in enumerate(picked.tolist()):
            weight = float(raw[pos])
            if weight <= 1e-6:
                continue
            out.append(
                TargetAllocation(
                    symbol=str(symbol[idx]),
                    target_weight=weight,
                    asset_type="STOCK",
                    score=float(score[idx]),
                    limit_guard_pct=_guard_for(board[idx]),
                    indicators={
                        "score": float(score[idx]),
                        "tow40": _finite(tow[idx]),
                        "tow20": _finite(tow20[idx]),
                        "ivol20": _finite(ivol[idx]),
                        "rv20": _finite(rv[idx]),
                        "amt_cv": _finite(cv[idx]),
                        "dvol20": _finite(dvol[idx]),
                        "amihud20": _finite(amihud[idx]),
                        "spike": _finite(spike[idx]),
                        "breadth60": _finite(regime["breadth"]),
                        "trend60": _finite(regime["trend60"]),
                        "ret10": _finite(regime["ret10"]),
                        "vol_ann": _finite(regime["vol_ann"]),
                        "thrust": _finite(regime["thrust"]),
                        "exposure": exposure,
                        "rank": float(rank[idx]),
                    },
                    rationale=reason,
                )
            )
        return out


STRATEGY_CLASS = V5OvernightIntradayStrategy
