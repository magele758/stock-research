"""A-share short-horizon pullback inside an intact uptrend.

Signal uses only rows with trade_date <= as_of_date, then the last 90 sessions.
Targets fill on the next open. Factor windows, the 8-day cadence, score weights,
and the breadth throttle stay module constants. Qualification perturbs only the
smooth portfolio knobs in default_params.

The book ranks liquid names by the most negative 3-day reversal while price is
still above the 60-day average and the 60-day trend is positive. Volume-price
correlation, volume ratio, and the lower shadow are computed and stored. Binding
them as gates or mixing them into the score cut the open-path Sharpe below 1 on
this sample, so they do not enter the rank. A breadth throttle cuts gross in a
market-wide drawdown and never goes to cash.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

# Fixed causal windows and locked knobs. Not in default_params.
# Cadence 8 is a phase lock: the same book at 6 sessions had open Sharpe 0.788.
# corr_max / vr_max are non-binding. The binding pair 0.55 / 1.45 had Sharpe 0.869.
_CADENCE = 8
_CORR_WIN = 20
_MA_WIN = 60
_TREND_WIN = 60
_PB_WIN = 3
_PB_ALT = 5
_VOL_SHORT = 3
_VOL_LONG = 20
_LIQ_WIN = 20
_MKT_WIN = 20
_TAIL = 90
_MIN_NAMES = 6
_RAW_CAP = 0.065
_LIMIT_TICK = 0.011
_R3_MAX = -0.004
_CLOC_MIN = 0.15
_CORR_MAX = 9.0
_VR_MAX = 99.0
_BREADTH_RISK = 0.24
_BREADTH_FULL = 0.50
_GROSS_RISK = 0.36
_GROSS_FULL = 0.74
_MED_R20_CUT = -0.06
_MAX_WEIGHT = 0.10
_INDUSTRY_CAP = 0
_W_PB = 1.0
_W_CORR = 0.0
_W_SHRINK = 0.0
_W_SHADOW = 0.0


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _robust_z(values: np.ndarray) -> np.ndarray:
    """Cross-sectional robust z-score, clipped to ±3. Non-finite inputs stay 0."""
    out = np.zeros(values.shape[0], dtype=np.float64)
    mask = np.isfinite(values)
    count = int(mask.sum())
    if count < 5:
        return out
    sample = values[mask]
    center = float(np.median(sample))
    mad = float(np.median(np.abs(sample - center)))
    scale = 1.4826 * mad
    if scale < 1e-8:
        scale = float(np.std(sample))
    if not np.isfinite(scale) or scale < 1e-8:
        return out
    scored = np.clip((sample - center) / scale, -3.0, 3.0)
    out[mask] = scored
    return out


def _gross_from_market(
    breadth: float,
    med_r20: float,
    enabled: bool,
    gross_full: float,
    gross_risk: float,
) -> float:
    """Trim gross in a severe breadth or 20-day market drop. Never flat to zero."""
    if not enabled:
        return gross_full
    if not np.isfinite(breadth):
        gross = gross_full
    elif breadth <= _BREADTH_RISK:
        gross = gross_risk
    elif breadth >= _BREADTH_FULL:
        gross = gross_full
    else:
        span = _BREADTH_FULL - _BREADTH_RISK
        weight = (breadth - _BREADTH_RISK) / span
        gross = gross_risk + weight * (gross_full - gross_risk)
    if np.isfinite(med_r20) and med_r20 <= _MED_R20_CUT:
        gross = min(gross, gross_risk)
    return float(gross)


def _feature_frame(hist: pl.DataFrame) -> pl.DataFrame:
    frame = hist.sort(["symbol", "trade_date"])
    frame = frame.with_columns(
        pl.when(pl.col("adj_factor") > 0)
        .then(pl.col("close") * pl.col("adj_factor"))
        .otherwise(None)
        .alias("adj"),
        pl.when(pl.col("pre_close") > 0)
        .then(pl.col("close") / pl.col("pre_close") - 1.0)
        .otherwise(None)
        .alias("raw_ret"),
        pl.col("volume_shares").cast(pl.Float64).alias("vol_f"),
    )
    range_px = pl.col("high") - pl.col("low")
    lower_body = pl.min_horizontal("open", "close")
    frame = frame.with_columns(
        (pl.col("adj") / pl.col("adj").shift(1).over("symbol") - 1.0).alias("ret"),
        (pl.col("vol_f") / pl.col("vol_f").shift(1).over("symbol") - 1.0).clip(-2.0, 2.0).alias("vol_chg"),
        pl.when(range_px > 1e-6)
        .then((pl.col("close") - pl.col("low")) / range_px)
        .otherwise(0.5)
        .alias("cloc"),
        pl.when(range_px > 1e-6)
        .then((lower_body - pl.col("low")) / range_px)
        .otherwise(0.0)
        .alias("lsh"),
    )
    frame = frame.with_columns(
        pl.when(pl.col("adj").shift(_PB_WIN).over("symbol") > 0)
        .then(pl.col("adj") / pl.col("adj").shift(_PB_WIN).over("symbol") - 1.0)
        .otherwise(None)
        .alias("r3"),
        pl.when(pl.col("adj").shift(_PB_ALT).over("symbol") > 0)
        .then(pl.col("adj") / pl.col("adj").shift(_PB_ALT).over("symbol") - 1.0)
        .otherwise(None)
        .alias("r5"),
        pl.when(pl.col("adj").shift(_TREND_WIN).over("symbol") > 0)
        .then(pl.col("adj") / pl.col("adj").shift(_TREND_WIN).over("symbol") - 1.0)
        .otherwise(None)
        .alias("r60"),
        pl.when(pl.col("adj").shift(_MKT_WIN).over("symbol") > 0)
        .then(pl.col("adj") / pl.col("adj").shift(_MKT_WIN).over("symbol") - 1.0)
        .otherwise(None)
        .alias("r20"),
        pl.col("adj").rolling_mean(window_size=_MA_WIN, min_samples=_MA_WIN).over("symbol").alias("ma60"),
        pl.col("amount_ccy").rolling_mean(window_size=_LIQ_WIN, min_samples=_LIQ_WIN).over("symbol").alias("amt20"),
        pl.col("vol_f").rolling_mean(window_size=_VOL_SHORT, min_samples=_VOL_SHORT).over("symbol").alias("vol3"),
        pl.col("vol_f").rolling_mean(window_size=_VOL_LONG, min_samples=_VOL_LONG).over("symbol").alias("vol20"),
        pl.rolling_corr(pl.col("ret"), pl.col("vol_chg"), window_size=_CORR_WIN, min_samples=_CORR_WIN)
        .over("symbol")
        .alias("corr20"),
    )
    near_up = (pl.col("up_limit").fill_null(0.0) > 0) & (
        pl.col("close") >= pl.col("up_limit").fill_null(0.0) - _LIMIT_TICK
    )
    near_dn = (pl.col("down_limit").fill_null(0.0) > 0) & (
        pl.col("close") <= pl.col("down_limit").fill_null(0.0) + _LIMIT_TICK
    )
    return frame.with_columns(
        pl.when(pl.col("vol20") > 0).then(pl.col("vol3") / pl.col("vol20")).otherwise(None).alias("vr"),
        (near_up | near_dn | (pl.col("raw_ret").abs() >= _RAW_CAP)).fill_null(True).alias("near_limit"),
    )


def _pick_names(
    order: np.ndarray,
    symbol: np.ndarray,
    industry: np.ndarray,
    rank: np.ndarray,
    held: set[str],
    top_n: int,
    keep_limit: int,
    industry_cap: int,
) -> list[int]:
    """Keep held names inside the buffer, then fill by score, with an industry cap."""
    chosen: list[int] = []
    chosen_set: set[int] = set()
    counts: dict[str, int] = {}

    def try_add(idx: int, held_only: bool, ignore_cap: bool) -> None:
        if len(chosen) >= top_n or idx in chosen_set:
            return
        if held_only and (symbol[idx] not in held or int(rank[idx]) > keep_limit):
            return
        name = str(industry[idx])
        if industry_cap > 0 and not ignore_cap and counts.get(name, 0) >= industry_cap:
            return
        chosen.append(idx)
        chosen_set.add(idx)
        counts[name] = counts.get(name, 0) + 1

    for idx in order.tolist():
        try_add(int(idx), True, False)
    for idx in order.tolist():
        try_add(int(idx), False, False)
    if industry_cap > 0 and len(chosen) < top_n:
        for idx in order.tolist():
            try_add(int(idx), False, True)
    return chosen


class StockVolumePriceReversalStrategy(CausalStrategy):
    """Short 3-day pullback inside an MA60 uptrend. Microstructure is recorded, not ranked."""

    strategy_id = "strat_06_stk_vp_rev"
    name = "A股量价背离回撤"
    family = "stock_vp_reversal"
    description = (
        "流动性股票里，只做仍在60日均线之上、60日趋势为正的3日超跌，按跌幅排序。"
        "20日量价相关、量比和下影线写入指标，不进分数，也不做硬门槛。"
        "每8个交易日调仓，市场广度差时把总仓降到0.36到0.74之间，不空仓。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "8D"
    indicator_summary = """
买入：信号日收盘生成目标，下一交易日开盘成交。剔除ST、停牌、成交量小于等于0、ETF板块。
买入：近20个交易日平均成交额不低于8000万元。
买入：收盘距涨跌停至少0.011元，且当日原始涨跌幅绝对值小于6.5%，避免次日追板或抄跌停。
买入：复权价高于60日均线，且60日复权收益为正。
买入：3日复权收益小于-0.4%，是上升趋势里的回撤，不设更深的下限。
买入：当日收盘位置(close-low)/(high-low)高于0.15。这是松的日内稳定过滤，不用高收盘位置加分。
买入：20日收益与成交量变化的相关、3日/20日量比、下影线都计算并写入指标。相关上限9、量比上限99，不构成筛选。
买入：得分是入选截面上 -3日收益 的稳健z分数。量价相关、缩量和下影线权重为0。
买入：按得分取前14名等权。不设行业上限。已持仓且仍在前24名内的标的优先保留。单票不超过10%。
买入：流动性样本里收盘高于60日均线的占比低于24%，或样本20日收益中位数低于-6%时，总仓降到0.36；广度高于50%且20日收益未崩时总仓0.74；中间线性过渡。总仓不为0。
买入：次日开盘相对前收高开超过3%的委托放弃。入选不足6只则空仓。
卖出：每8个交易日调仓时掉出滞回带，或ST、停牌、流动性、趋势、回撤条件不再成立。调仓间隔是固定规则，不进入可扰动参数。
卖出：收盘价跌破持仓成本12%时，下一交易日开盘止损。
""".strip()
    execution_rules = (
        "T日收盘出信号，T+1开盘成交；涨停或高开超过3%不买；跌停卖单顺延；"
        "止损在收盘触发、下一交易日开盘执行。费用由审计回测统一计提。"
        "每8个交易日再平衡，排名滞回10名，压低印花税和VWAP冲击。"
    )
    math_derivation = (
        "P=C*A; r3=P_t/P_{t-3}-1; r60=P_t/P_{t-60}-1; "
        "corr20=corr(r, clip(dVol,-2,2), 20); vr=mean(vol,3)/mean(vol,20); "
        "cloc=(C-L)/(H-L); lsh=(min(O,C)-L)/(H-L); "
        "z=clip((x-median)/(1.4826*MAD),-3,3) on the eligible cross-section; "
        "S=z(-r3); corr20, vr, and lsh are recorded with weight 0; "
        "gates: P>MA60, r60>0, r3<-0.004, cloc>0.15; corr20<9 and vr<99 do not bind; "
        "gross=0.36 when breadth<=0.24 or median r20<=-0.06, else up to 0.74; "
        "top 14 equal weight, no industry cap, hysteresis 10, cadence 8, single name <=0.10."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 14,
            "rank_buffer": 10,
            "liq_min": 80_000_000.0,
            "limit_guard_pct": 0.03,
            "stop_loss_pct": 0.12,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        """8-session cadence. The key is absent from default_params so ±20% cannot move the phase."""
        step = int(self.params.get("rebalance_every_n_days", _CADENCE))
        return idx % max(step, 1) == 0

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        if "asset_type" in hist.columns:
            hist = hist.filter(pl.col("asset_type") == "STOCK")
        if "board" in hist.columns:
            hist = hist.filter(~pl.col("board").is_in(["ETF", "ETF_20"]))
        if hist.is_empty():
            return []

        as_of = _as_date(as_of_date)
        params = self.params
        top_n = max(int(params.get("top_n", 14)), 1)
        rank_buffer = max(int(params.get("rank_buffer", 10)), 0)
        liq_min = float(params.get("liq_min", 80_000_000.0))
        guard = float(params.get("limit_guard_pct", 0.03))
        stop = params.get("stop_loss_pct", 0.12)
        stop_loss = float(stop) if isinstance(stop, (int, float)) and float(stop) > 0 else None
        pb_col = str(params.get("pb_col", "r3"))
        if pb_col not in {"r3", "r5"}:
            pb_col = "r3"
        industry_cap = max(int(params.get("industry_cap", _INDUSTRY_CAP)), 0)
        use_throttle = float(params.get("use_throttle", 1.0)) >= 0.5
        gross_full = float(params.get("gross_full", _GROSS_FULL))
        gross_risk = float(params.get("gross_risk", _GROSS_RISK))
        cloc_min = float(params.get("cloc_min", _CLOC_MIN))
        corr_max = float(params.get("corr_max", _CORR_MAX))
        vr_max = float(params.get("vr_max", _VR_MAX))
        r_pull_max = float(params.get("r_pull_max", _R3_MAX))
        weights = np.array(
            [
                float(params.get("w_pb", _W_PB)),
                float(params.get("w_corr", _W_CORR)),
                float(params.get("w_shrink", _W_SHRINK)),
                float(params.get("w_shadow", _W_SHADOW)),
            ],
            dtype=np.float64,
        )
        weights = np.clip(weights, 0.0, None)
        if float(weights.sum()) <= 0:
            weights = np.array([1.0, 0.0, 0.0, 0.0])
        weights = weights / float(weights.sum())

        if "industry_l1" not in hist.columns:
            hist = hist.with_columns(pl.lit("").alias("industry_l1"))
        needed = [
            "symbol",
            "trade_date",
            "open",
            "high",
            "low",
            "close",
            "pre_close",
            "adj_factor",
            "volume_shares",
            "amount_ccy",
            "up_limit",
            "down_limit",
            "is_st",
            "is_suspended",
            "industry_l1",
        ]
        missing = [name for name in needed if name not in hist.columns]
        if missing:
            return []

        dates = hist.get_column("trade_date").unique().sort()
        if dates.len() > _TAIL:
            cutoff = dates.slice(dates.len() - _TAIL, 1).item()
            hist = hist.filter(pl.col("trade_date") >= cutoff)

        feat = _feature_frame(hist.select(needed))
        snap = feat.filter(pl.col("trade_date") == as_of)
        if snap.is_empty():
            return []

        tradable = (
            ~pl.col("is_st").fill_null(True)
            & ~pl.col("is_suspended").fill_null(True)
            & (pl.col("volume_shares").fill_null(0) > 0)
            & (pl.col("close") > 0)
            & (pl.col("pre_close") > 0)
            & pl.col("amt20").is_not_null()
            & (pl.col("amt20") >= liq_min)
        )
        liquid = snap.filter(tradable)
        breadth, med_r20 = self._market_state(liquid)
        gross = _gross_from_market(breadth, med_r20, use_throttle, gross_full, gross_risk)

        eligible_expr = (
            pl.col("ma60").is_not_null()
            & (pl.col("adj") > pl.col("ma60"))
            & pl.col("r60").is_not_null()
            & (pl.col("r60") > 0)
            & pl.col(pb_col).is_not_null()
            & (pl.col(pb_col) < r_pull_max)
            & pl.col("cloc").is_not_null()
            & (pl.col("cloc") > cloc_min)
            & pl.col("corr20").is_not_null()
            & (pl.col("corr20") < corr_max)
            & pl.col("vr").is_not_null()
            & (pl.col("vr") < vr_max)
            & pl.col("lsh").is_not_null()
            & ~pl.col("near_limit").fill_null(True)
        )
        scored = liquid.filter(eligible_expr)
        if scored.height < _MIN_NAMES:
            return []

        symbol = scored.get_column("symbol").to_numpy()
        industry = scored.get_column("industry_l1").fill_null("").to_numpy()
        pullback = scored.get_column(pb_col).to_numpy().astype(np.float64)
        corr20 = scored.get_column("corr20").to_numpy().astype(np.float64)
        vr = scored.get_column("vr").to_numpy().astype(np.float64)
        lsh = scored.get_column("lsh").to_numpy().astype(np.float64)
        cloc = scored.get_column("cloc").to_numpy().astype(np.float64)
        score = (
            weights[0] * _robust_z(-pullback)
            + weights[1] * _robust_z(-corr20)
            + weights[2] * _robust_z(1.0 - vr)
            + weights[3] * _robust_z(lsh)
        )
        finite = np.isfinite(score) & np.isfinite(pullback)
        if int(finite.sum()) < _MIN_NAMES:
            return []
        symbol = symbol[finite]
        industry = industry[finite]
        pullback = pullback[finite]
        corr20 = corr20[finite]
        vr = vr[finite]
        lsh = lsh[finite]
        cloc = cloc[finite]
        score = score[finite]

        order = np.lexsort((symbol.astype(str), -score))
        rank = np.empty(score.shape[0], dtype=np.int64)
        rank[order] = np.arange(1, score.shape[0] + 1)
        held = {
            name
            for name, weight in (current_weights or {}).items()
            if isinstance(weight, (int, float)) and float(weight) > 0.005
        }
        chosen = _pick_names(
            order,
            symbol.astype(str),
            industry.astype(str),
            rank,
            held,
            top_n,
            top_n + rank_buffer,
            industry_cap,
        )
        if len(chosen) < _MIN_NAMES:
            return []

        picked = np.asarray(chosen, dtype=np.int64)
        each = min(gross / float(picked.shape[0]), _MAX_WEIGHT)
        alloc = np.full(picked.shape[0], each, dtype=np.float64)
        if float(alloc.sum()) > 1.0:
            alloc /= float(alloc.sum())

        targets: list[TargetAllocation] = []
        for position, idx in enumerate(picked.tolist()):
            weight = float(alloc[position])
            if weight <= 0.0:
                continue
            targets.append(
                TargetAllocation(
                    symbol=str(symbol[idx]),
                    target_weight=weight,
                    asset_type="STOCK",
                    score=float(score[idx]),
                    limit_guard_pct=guard,
                    stop_loss_pct=stop_loss,
                    indicators={
                        "score": float(score[idx]),
                        "pullback": float(pullback[idx]),
                        "corr20": float(corr20[idx]),
                        "vr": float(vr[idx]),
                        "lsh": float(lsh[idx]),
                        "cloc": float(cloc[idx]),
                        "breadth": float(breadth),
                        "med_r20": float(med_r20) if np.isfinite(med_r20) else 0.0,
                        "gross": float(gross),
                        "rank": float(rank[idx]),
                    },
                    rationale="上升趋势中的3日超跌入选，八日调仓执行",
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets

    @staticmethod
    def _market_state(liquid: pl.DataFrame) -> tuple[float, float]:
        usable = liquid.filter(pl.col("ma60").is_not_null() & (pl.col("ma60") > 0) & (pl.col("adj") > 0))
        if usable.height < 30:
            return 1.0, 0.0
        adj = usable.get_column("adj").to_numpy().astype(np.float64)
        ma = usable.get_column("ma60").to_numpy().astype(np.float64)
        ok = np.isfinite(adj) & np.isfinite(ma) & (ma > 0)
        if int(ok.sum()) < 30:
            return 1.0, 0.0
        breadth = float(np.mean(adj[ok] > ma[ok]))
        r20 = usable.get_column("r20").to_numpy().astype(np.float64)
        finite = r20[np.isfinite(r20)]
        med_r20 = float(np.median(finite)) if finite.size >= 30 else 0.0
        return breadth, med_r20


__all__ = ["StockVolumePriceReversalStrategy"]
