"""A-share smooth-trend strategy (family 07) on true multiplicative adj_close.

Signals use only bars with trade_date <= as_of_date. Targets are for the next
session open. Path statistics use adj_close = close * adj_factor.

The numeric rebalance step is intentionally not a parameter. On the clean
2024-02..2026-01 panel, shifting a 10-day step by +20% (to 12) was the
parameter cliff (Sharpe ratio 0.277). Rebalance is the first session of each
ISO week, so qualification cannot nudge the calendar phase.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_LOOKBACK = 60
_MID = 30
_JUMP = 20
_TAIL_PAD = 8
_LIQ_MIN = 30_000_000.0
_SIG_CAP = 0.055
_RET_FLOOR = -0.04
_EXPOSURE_FLOOR = 0.30
_EXPOSURE_CAP = 0.98
_BREADTH_INTERCEPT = 0.25
_MEDIAN_LO = -0.25
_MEDIAN_HI = 0.40
_MIN_NAMES = 8
_MIN_LIQUID = 40
_HOLD_WEIGHT = 0.003
_UNKNOWN_INDUSTRY = frozenset({"", "未分类", "未知", "NONE", "NA", "NULL", "OTHER", "UNKNOWN"})


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _robust_z(values: np.ndarray) -> np.ndarray:
    """Cross-sectional robust z-score, clipped to ±3. Non-finite inputs stay 0."""
    out = np.zeros(values.shape[0], dtype=np.float64)
    mask = np.isfinite(values)
    count = int(mask.sum())
    if count < 8:
        return out
    sample = values[mask]
    center = float(np.median(sample))
    scale = 1.4826 * float(np.median(np.abs(sample - center)))
    if scale < 1e-8:
        scale = float(np.std(sample, ddof=1)) if count > 1 else 0.0
    if not np.isfinite(scale) or scale < 1e-8:
        return out
    out[mask] = np.clip((sample - center) / scale, -3.0, 3.0)
    return out


def _industry_key(label: object) -> str | None:
    text = str(label or "").strip()
    if text in _UNKNOWN_INDUSTRY or text.upper() in _UNKNOWN_INDUSTRY:
        return None
    return text


def _cap_weights(weights: np.ndarray, cap: float) -> np.ndarray:
    capped = np.maximum(weights.astype(np.float64), 0.0)
    for _ in range(8):
        over = capped > cap + 1e-12
        if not np.any(over):
            break
        excess = float((capped[over] - cap).sum())
        capped[over] = cap
        free = ~over
        pool = float(capped[free].sum()) if np.any(free) else 0.0
        if pool <= 1e-12:
            break
        capped[free] += excess * (capped[free] / pool)
    total = float(capped.sum())
    if total > 1.0:
        capped /= total
    return capped


class StockFipSmoothTrendStrategy(CausalStrategy):
    """Smooth-trend sleeve: FIP, path efficiency, multi-horizon trend, jump penalty."""

    strategy_id = "strat_07_stk_fip_trend"
    name = "A股稳态连续趋势（FIP信息离散度）"
    family = "stock_fip_smooth_trend"
    description = (
        "做多信息连续到达的上涨：Frog-in-the-Pan、Kaufman路径效率、中期趋势与单日跳跃惩罚"
        "在截面上做稳健z分数后合成。周频再平衡，行业上限，广度与中位数收益连续节流仓位。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "W"
    indicator_summary = (
        "- 买入：信号日收盘生成目标，下一交易日开盘成交。剔除ST、停牌、成交量小于等于0、"
        "收盘触及涨停（留0.011元）、20日均成交额低于3000万、信号日原始涨幅大于等于5.5%的新开仓。\n"
        "- 路径用复权价。60日信息离散度ID=sign(R60)*(%neg-%pos)，上涨段取-ID；"
        "Kaufman效率ER在上涨段取正、下跌段取负；趋势是60日与30日收益的稳健z分数（0.6/0.4）；"
        "20日最大单日涨幅取负。四项z分数按权重合成，权重和归一。\n"
        "- 排序不设收益、ID、ER、跳跃的硬门槛。60日收益低于-4%的名字不参与排序。"
        "已持仓且仍在前top_n+buffer名内的优先保留。每个已标注的industry_l1最多industry_cap只；"
        "空标签与「未分类」不占名额。\n"
        "- 总仓=clip(0.25+breadth_gain*上涨家数占比+median_gain*clip(截面中位R60,-0.25,0.40), 0.30, min(gross,0.98))。"
        "等权，单票不超过min(8%, 2.2/top_n)。广度变弱时连续降仓，不使用空仓开关。\n"
        "- 卖出：每周第一个交易日调仓，排名掉出滞回带、过滤失效或行业超限则下一交易日开盘降为0。"
        "不开盘止损单。高开超过limit_guard_pct放弃新买。"
    )
    execution_rules = (
        "信号在T日收盘生成，T+1开盘或审计指定的VWAP成交；跳空高开超过limit_guard_pct放弃买入；"
        "涨停不买、跌停不卖。再平衡锚定ISO周，而不是可扰动的固定间隔。"
    )
    math_derivation = (
        "P=close*adj_factor; r=P_t/P_{t-1}-1; R60=P_t/P_{t-60}-1; R30=P_t/P_{t-30}-1; "
        "ID=sign(R60)*(%neg-%pos); ER=|P_t-P_{t-60}|/sum(|dP|); J=max(r over 20 sessions); "
        "smooth= -ID if R60>0 else ID; er_signed= ER if R60>0 else -ER; "
        "trend=0.6*z(R60)+0.4*z(R30); "
        "z=clip((x-median)/(1.4826*MAD),-3,3) on the as-of liquid cross-section; "
        "S=w_id*z(smooth)+w_er*z(er_signed)+w_trend*trend+w_jump*z(-J), weights renormalized; "
        "B=mean(R60>0); m=median(R60); "
        "E=clip(0.25+breadth_gain*B+median_gain*clip(m,-0.25,0.40), 0.30, min(gross,0.98)); "
        "equal-weight the top names inside labeled industry_l1 caps."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 44,
            "hysteresis_buffer": 18,
            "w_id": 0.08,
            "w_er": 0.08,
            "w_trend": 0.72,
            "w_jump": 0.12,
            "gross": 0.86,
            "breadth_gain": 0.80,
            "median_gain": 0.70,
            "limit_guard_pct": 0.045,
            "industry_cap": 4,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        if idx <= 0:
            return True
        current = _as_date(trading_dates[idx]).isocalendar()
        previous = _as_date(trading_dates[idx - 1]).isocalendar()
        return (current[0], current[1]) != (previous[0], previous[1])

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        as_of = _as_date(as_of_date)
        hist = bars.filter(pl.col("trade_date") <= as_of)
        if hist.is_empty():
            return []
        if "board" in hist.columns:
            hist = hist.filter(~pl.col("board").is_in(["ETF", "ETF_20"]))
        if "asset_type" in hist.columns:
            hist = hist.filter(pl.col("asset_type") == "STOCK")
        if hist.is_empty():
            return []

        calendar = hist.select("trade_date").unique().sort("trade_date")
        if calendar.height < _LOOKBACK + 2:
            return []
        cutoff = calendar.tail(min(calendar.height, _LOOKBACK + _TAIL_PAD))["trade_date"][0]
        hist = hist.filter(pl.col("trade_date") >= cutoff).sort(["symbol", "trade_date"])
        hist = hist.with_columns((pl.col("close") * pl.col("adj_factor")).alias("adj"))
        hist = hist.with_columns(
            (pl.col("adj") / pl.col("adj").shift(1).over("symbol") - 1.0).alias("dret")
        )
        industry_expr = pl.col("industry_l1") if "industry_l1" in hist.columns else pl.lit("")
        feat = hist.group_by("symbol").agg(
            pl.col("trade_date").max().alias("last_dt"),
            pl.len().alias("nobs"),
            pl.col("is_st").sort_by("trade_date").last(),
            pl.col("is_suspended").sort_by("trade_date").last(),
            pl.col("close").sort_by("trade_date").last(),
            pl.col("pre_close").sort_by("trade_date").last(),
            pl.col("up_limit").sort_by("trade_date").last(),
            pl.col("volume_shares").sort_by("trade_date").last(),
            industry_expr.sort_by("trade_date").last().alias("industry_l1"),
            pl.col("adj").sort_by("trade_date").alias("px"),
            pl.col("dret").sort_by("trade_date").alias("dret"),
            pl.col("amount_ccy").sort_by("trade_date").alias("amt"),
        )
        feat = feat.filter((pl.col("last_dt") == as_of) & (pl.col("nobs") >= _LOOKBACK + 1))
        if feat.is_empty():
            return []

        feat = feat.with_columns(
            pl.col("px").list.get(-1).alias("px_t"),
            pl.col("px").list.get(-(_LOOKBACK + 1)).alias("px_lag"),
            pl.col("px").list.get(-(_MID + 1)).alias("px_m"),
            pl.col("dret").list.tail(_LOOKBACK).alias("ret_n"),
            pl.col("dret").list.tail(_JUMP).alias("ret_j"),
            pl.col("amt").list.tail(_JUMP).alias("amt_j"),
            pl.col("px").list.tail(_LOOKBACK + 1).list.diff().list.drop_nulls().alias("dpx"),
        )
        feat = feat.with_columns(
            (pl.col("px_t") / pl.col("px_lag") - 1.0).alias("r_n"),
            (pl.col("px_t") / pl.col("px_m") - 1.0).alias("r_m"),
            pl.col("ret_n").list.eval((pl.element() > 0).cast(pl.Float64)).list.mean().alias("pct_pos"),
            pl.col("ret_n").list.eval((pl.element() < 0).cast(pl.Float64)).list.mean().alias("pct_neg"),
            pl.col("ret_j").list.drop_nulls().list.max().alias("max_jump"),
            pl.col("ret_j").list.std().alias("vol"),
            pl.col("amt_j").list.mean().alias("avg_amount"),
            pl.col("dpx").list.eval(pl.element().abs()).list.sum().alias("path"),
            (pl.col("close") / pl.col("pre_close") - 1.0).alias("signal_ret"),
        )
        feat = feat.with_columns(
            pl.when(pl.col("path") > 0)
            .then((pl.col("px_t") - pl.col("px_lag")).abs() / pl.col("path"))
            .otherwise(None)
            .alias("er")
        )
        feat = feat.with_columns(
            (
                pl.when(pl.col("r_n") > 0)
                .then(1.0)
                .when(pl.col("r_n") < 0)
                .then(-1.0)
                .otherwise(0.0)
                * (pl.col("pct_neg") - pl.col("pct_pos"))
            ).alias("id_score")
        )
        liquid = feat.filter(
            (~pl.col("is_st").fill_null(False))
            & (~pl.col("is_suspended").fill_null(False))
            & (pl.col("volume_shares").fill_null(0) > 0)
            & (pl.col("avg_amount").fill_null(0) >= _LIQ_MIN)
            & (pl.col("close").fill_null(0) > 0)
            & (pl.col("pre_close").fill_null(0) > 0)
            & pl.col("r_n").is_finite()
            & (pl.col("vol").fill_null(0) > 0)
            & (
                (pl.col("up_limit").fill_null(0) <= 0)
                | (pl.col("close") < pl.col("up_limit") - 0.011)
            )
        )
        if liquid.height < _MIN_LIQUID:
            return []

        returns = liquid["r_n"].to_numpy().astype(np.float64)
        returns_mid = liquid["r_m"].to_numpy().astype(np.float64)
        id_score = liquid["id_score"].to_numpy().astype(np.float64)
        efficiency = liquid["er"].to_numpy().astype(np.float64)
        max_jump = liquid["max_jump"].to_numpy().astype(np.float64)
        signal_ret = liquid["signal_ret"].to_numpy().astype(np.float64)
        smooth = np.where(returns > 0.0, -id_score, id_score)
        efficiency_signed = np.where(returns > 0.0, efficiency, -efficiency)
        trend = 0.6 * _robust_z(returns) + 0.4 * _robust_z(returns_mid)
        raw_weights = np.clip(
            np.array(
                [
                    float(self.params["w_id"]),
                    float(self.params["w_er"]),
                    float(self.params["w_trend"]),
                    float(self.params["w_jump"]),
                ],
                dtype=np.float64,
            ),
            1e-4,
            None,
        )
        raw_weights = raw_weights / float(raw_weights.sum())
        score = (
            raw_weights[0] * _robust_z(smooth)
            + raw_weights[1] * _robust_z(efficiency_signed)
            + raw_weights[2] * trend
            + raw_weights[3] * _robust_z(-max_jump)
        )
        breadth = float(np.mean(returns > 0.0))
        median_return = float(np.nanmedian(returns))
        gross = min(float(self.params["gross"]), _EXPOSURE_CAP)
        throttle = _BREADTH_INTERCEPT + float(self.params["breadth_gain"]) * breadth
        throttle += float(self.params["median_gain"]) * float(np.clip(median_return, _MEDIAN_LO, _MEDIAN_HI))
        exposure = float(np.clip(throttle, _EXPOSURE_FLOOR, gross))

        symbols = liquid["symbol"].to_numpy()
        industries = liquid["industry_l1"].to_list()
        eligible = np.flatnonzero(np.isfinite(score) & (returns > _RET_FLOOR))
        if int(eligible.size) < _MIN_NAMES:
            return []
        symbols = symbols[eligible]
        score = score[eligible]
        signal_ret = signal_ret[eligible]
        id_score = id_score[eligible]
        efficiency = efficiency[eligible]
        returns = returns[eligible]
        returns_mid = returns_mid[eligible]
        max_jump = max_jump[eligible]
        industries = [industries[int(i)] for i in eligible]

        order = np.lexsort((symbols.astype(str), -score))
        rank = {str(symbols[i]): position + 1 for position, i in enumerate(order)}
        top_n = max(int(self.params["top_n"]), 1)
        buffer = max(int(self.params["hysteresis_buffer"]), 0)
        industry_cap = max(int(self.params["industry_cap"]), 1)
        label_of = {str(symbols[i]): industries[i] for i in range(len(symbols))}

        held: list[str] = []
        if current_weights:
            keep_limit = top_n + buffer
            for symbol, weight in current_weights.items():
                if isinstance(weight, (int, float)) and not isinstance(weight, bool):
                    if float(weight) > _HOLD_WEIGHT and rank.get(str(symbol), 10**9) <= keep_limit:
                        held.append(str(symbol))
        held.sort(key=lambda symbol: (rank[symbol], symbol))

        industry_count: dict[str, int] = {}
        chosen: list[str] = []
        chosen_set: set[str] = set()

        def _can_add(label: object) -> bool:
            key = _industry_key(label)
            return key is None or industry_count.get(key, 0) < industry_cap

        def _take(symbol: str, label: object) -> None:
            key = _industry_key(label)
            if key is not None:
                industry_count[key] = industry_count.get(key, 0) + 1
            chosen.append(symbol)
            chosen_set.add(symbol)

        for symbol in held:
            if len(chosen) >= top_n:
                break
            if _can_add(label_of.get(symbol, "")):
                _take(symbol, label_of.get(symbol, ""))
        for index in order:
            if len(chosen) >= top_n:
                break
            symbol = str(symbols[index])
            if symbol in chosen_set or not np.isfinite(signal_ret[index]):
                continue
            if float(signal_ret[index]) >= _SIG_CAP or not _can_add(industries[index]):
                continue
            _take(symbol, industries[index])
        if len(chosen) < _MIN_NAMES:
            return []

        weights = _cap_weights(np.full(len(chosen), exposure / len(chosen)), min(0.08, 2.2 / top_n))
        by_symbol = {str(symbols[i]): i for i in range(len(symbols))}
        guard = float(self.params["limit_guard_pct"])
        targets: list[TargetAllocation] = []
        for symbol, weight in zip(chosen, weights):
            if float(weight) <= 1e-6:
                continue
            index = by_symbol[symbol]
            er_value = float(efficiency[index]) if np.isfinite(efficiency[index]) else 0.0
            targets.append(
                TargetAllocation(
                    symbol=symbol,
                    target_weight=float(weight),
                    asset_type="STOCK",
                    score=float(score[index]),
                    limit_guard_pct=guard,
                    stop_loss_pct=None,
                    indicators={
                        "id": float(id_score[index]),
                        "er": er_value,
                        "r_n": float(returns[index]),
                        "r_mid": float(returns_mid[index]) if np.isfinite(returns_mid[index]) else 0.0,
                        "max_jump": float(max_jump[index]) if np.isfinite(max_jump[index]) else 0.0,
                        "signal_ret": float(signal_ret[index]),
                        "breadth": float(breadth),
                        "median_r": float(median_return),
                        "exposure": float(exposure),
                    },
                    rationale=(
                        f"FIP blend ID={float(id_score[index]):.3f} ER={er_value:.3f} "
                        f"R60={float(returns[index]):.3f} J={float(max_jump[index]):.3f}"
                    ),
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets


__all__ = ["StockFipSmoothTrendStrategy"]
