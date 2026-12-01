"""A-share industry relative strength plus volatility-contraction breakout.

Signals use only bars with trade_date <= as_of_date. Targets fill on the next
session open. Windows and score weights are module constants so qualification
perturbs portfolio knobs, not the factor definition.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_TAIL = 100
_R20 = 20
_R60 = 60
_VOL_FAST = 10
_VOL_SLOW = 40
_LIQ_WIN = 20
_HIGH_WIN = 60
_PROX_MIN = 0.85
_VCP_MIN = 0.05
_VCP_MAX = 1.20
_LIMIT_MAIN = 0.065
_LIMIT_GROWTH = 0.12
_BREADTH_THROTTLE = 0.40
_GROSS_FULL = 0.98
_GROSS_FLOOR = 0.72
_MAX_WEIGHT = 0.10
_MIN_NAMES = 4
_IND_CAP = 2
_MIN_REAL_INDUSTRIES = 8
_MIN_INDUSTRY_PEERS = 4
_W_RS20 = 0.36
_W_RS60 = 0.18
_W_VCP = 0.28
_W_TIGHT = 0.12
_W_PROX = 0.06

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


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _robust_z(values: np.ndarray) -> np.ndarray:
    """Cross-sectional robust z-score, clipped to ±3. Non-finite inputs stay 0."""
    out = np.zeros(values.shape[0], dtype=np.float64)
    mask = np.isfinite(values)
    if int(mask.sum()) < 5:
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


def _industry_key(label: object) -> str:
    text = str(label or "").strip()
    if text in _DEGENERATE:
        return ""
    return text


def _feature_frame(hist: pl.DataFrame) -> pl.DataFrame:
    frame = hist.sort(["symbol", "trade_date"])
    frame = frame.with_columns(
        pl.when(pl.col("adj_factor") > 0)
        .then(pl.col("close") * pl.col("adj_factor"))
        .otherwise(None)
        .alias("adj"),
        pl.when(pl.col("adj_factor") > 0)
        .then(pl.col("high") * pl.col("adj_factor"))
        .otherwise(None)
        .alias("adj_high"),
        pl.when(pl.col("pre_close") > 0)
        .then(pl.col("close") / pl.col("pre_close") - 1.0)
        .otherwise(None)
        .alias("raw_ret"),
    )
    frame = frame.with_columns(
        (pl.col("adj") / pl.col("adj").shift(1).over("symbol") - 1.0).alias("ret")
    )
    frame = frame.with_columns(
        (pl.col("adj") / pl.col("adj").shift(_R20).over("symbol") - 1.0).alias("r20"),
        (pl.col("adj") / pl.col("adj").shift(_R60).over("symbol") - 1.0).alias("r60"),
        pl.col("ret").rolling_std(window_size=_VOL_FAST, min_samples=_VOL_FAST).over("symbol").alias("vol10"),
        pl.col("ret").rolling_std(window_size=_VOL_SLOW, min_samples=_VOL_SLOW).over("symbol").alias("vol40"),
        pl.col("adj_high").rolling_max(window_size=_HIGH_WIN, min_samples=_HIGH_WIN).over("symbol").alias("high60"),
        pl.col("amount_ccy").rolling_mean(window_size=_LIQ_WIN, min_samples=_LIQ_WIN).over("symbol").alias("amt20"),
    )
    return frame.with_columns(
        pl.when(pl.col("vol40") > 1e-6)
        .then(pl.col("vol10") / pl.col("vol40"))
        .otherwise(None)
        .alias("vcp"),
        pl.when(pl.col("high60") > 0)
        .then(pl.col("adj") / pl.col("high60"))
        .otherwise(None)
        .alias("prox"),
        pl.when(pl.col("board").is_in(["STAR", "CHINEXT"]))
        .then(pl.col("raw_ret") >= _LIMIT_GROWTH)
        .otherwise(pl.col("raw_ret") >= _LIMIT_MAIN)
        .fill_null(True)
        .alias("near_limit"),
    )


class StockIndustryRsVcpStrategy(CausalStrategy):
    """Industry leaders in a volatility contraction, sized for A-share tradability."""

    strategy_id = "strat_09_stk_rs_vcp"
    name = "A股行业相对强度与波动收缩"
    family = "stock_industry_rs_vcp"
    description = (
        "在申万/新浪一级行业内挑选相对强度领先、10日波动相对40日收缩、"
        "且贴近60日高点的流动性龙头。十日调仓，单行业至多两只，广度不足时降仓。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "10D"
    indicator_summary = (
        "- 买入：非ST、非停牌、成交量大于0，20日均成交额不低于1亿元；"
        "主板信号日涨幅小于6.5%，创业板或科创板小于12%，且收盘未触及涨停。\n"
        "- 买入：60日复权收益为正，复权价不低于60日最高价的85%，"
        "波动收缩比 Vol10/Vol40 落在 0.05 到 1.20。\n"
        "- 买入：20日与60日收益相对一级行业中位数（行业标签不可用时相对全市场中位数）"
        "领先，或所在行业的20日与60日中位数同时强于市场。\n"
        "- 排序：0.36*z(RS20)+0.18*z(RS60)+0.28*z(-VCP)+0.12*z(-Vol10)+0.06*z(贴近高点)。"
        "取前14名等权；已持仓且仍在前26名内优先保留。真实行业标签下每个行业最多2只。\n"
        "- 仓位：可交易股票里20日上涨家数占比低于40%时，总仓从0.98线性降到不低于0.72。"
        "单票不超过10%。次日高开超过3%不买，收盘较成本下跌9%则下一交易日止损。"
    )
    execution_rules = (
        "信号在 T 日收盘生成，T+1 开盘成交；跳空高开超过 3% 放弃买入；"
        "单票止损 9%；组合每 10 个交易日再平衡，持仓滞回 12 名。"
    )
    math_derivation = (
        "P=close*adj_factor; R20=P_t/P_{t-20}-1; R60=P_t/P_{t-60}-1; "
        "RS=R-median(R|industry_l1), or market median when fewer than 8 real industries; "
        "VCP=stdev_10(r)/stdev_40(r); tightness=stdev_10(r); "
        "prox=P_t/max(high*adj_factor over 60 sessions). "
        "Score=0.36*z(RS20)+0.18*z(RS60)+0.28*z(-VCP)+0.12*z(-tightness)+0.06*z(prox), "
        "z clipped to ±3 on the signal-day cross-section. "
        "Hold the top 14 names, at most 2 per real industry, gross scaled by breadth."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 14,
            "rank_buffer": 12,
            "rebalance_every_n_days": 10,
            "limit_guard_pct": 0.03,
            "stop_loss_pct": 0.09,
            "liq_min": 100_000_000.0,
        }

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

        needed = [
            "symbol",
            "trade_date",
            "close",
            "high",
            "pre_close",
            "adj_factor",
            "volume_shares",
            "amount_ccy",
            "board",
            "is_st",
            "is_suspended",
        ]
        if any(name not in hist.columns for name in needed):
            return []

        as_of = _as_date(as_of_date)
        params = self.params
        top_n = max(int(params.get("top_n", 14)), 1)
        rank_buffer = max(int(params.get("rank_buffer", 12)), 0)
        liq_min = float(params.get("liq_min", 100_000_000.0))
        guard = float(params.get("limit_guard_pct", 0.03))
        stop = params.get("stop_loss_pct", 0.09)
        stop_loss = float(stop) if isinstance(stop, (int, float)) and float(stop) > 0 else None

        dates = hist.get_column("trade_date").unique().sort()
        if dates.len() > _TAIL:
            cutoff = dates.slice(dates.len() - _TAIL, 1).item()
            hist = hist.filter(pl.col("trade_date") >= cutoff)
        keep = needed + [name for name in ("industry_l1", "float_market_cap", "up_limit") if name in hist.columns]
        feat = _feature_frame(hist.select(keep))
        snap = feat.filter(pl.col("trade_date") == as_of)
        if snap.is_empty():
            return []

        tradable = (
            ~pl.col("is_st").fill_null(True)
            & ~pl.col("is_suspended").fill_null(True)
            & (pl.col("volume_shares").fill_null(0) > 0)
            & pl.col("amt20").is_not_null()
            & (pl.col("amt20") >= liq_min)
            & pl.col("r20").is_not_null()
            & pl.col("r60").is_not_null()
            & pl.col("vcp").is_not_null()
            & pl.col("prox").is_not_null()
            & pl.col("vol10").is_not_null()
        )
        if "up_limit" in snap.columns:
            tradable = tradable & (
                pl.col("up_limit").is_null()
                | (pl.col("up_limit") <= 0)
                | (pl.col("close") < pl.col("up_limit") - 0.011)
            )
        liquid = snap.filter(tradable)
        if liquid.height < _MIN_NAMES:
            return []

        symbol = liquid.get_column("symbol").to_numpy()
        r20 = liquid.get_column("r20").to_numpy().astype(np.float64)
        r60 = liquid.get_column("r60").to_numpy().astype(np.float64)
        vcp = liquid.get_column("vcp").to_numpy().astype(np.float64)
        prox = liquid.get_column("prox").to_numpy().astype(np.float64)
        vol10 = liquid.get_column("vol10").to_numpy().astype(np.float64)
        near_limit = liquid.get_column("near_limit").to_numpy().astype(bool)
        board = liquid.get_column("board").to_list()
        if "industry_l1" in liquid.columns:
            industry = [_industry_key(item) for item in liquid.get_column("industry_l1").to_list()]
        else:
            industry = [""] * liquid.height
        if "float_market_cap" in liquid.columns:
            float_cap = liquid.get_column("float_market_cap").to_numpy().astype(np.float64)
        else:
            float_cap = np.full(liquid.height, np.nan)

        rs20, rs60, hot, use_cap = _relative_strength(r20, r60, industry)
        breadth = float(np.mean(r20 > 0.0))
        if breadth < _BREADTH_THROTTLE:
            gross = _GROSS_FLOOR + (_GROSS_FULL - _GROSS_FLOOR) * (breadth / _BREADTH_THROTTLE)
        else:
            gross = _GROSS_FULL

        score = (
            _W_RS20 * _robust_z(rs20)
            + _W_RS60 * _robust_z(rs60)
            + _W_VCP * _robust_z(-vcp)
            + _W_TIGHT * _robust_z(-vol10)
            + _W_PROX * _robust_z(prox)
        )
        eligible = (
            np.isfinite(score)
            & (r60 > 0.0)
            & (prox >= _PROX_MIN)
            & (vcp >= _VCP_MIN)
            & (vcp <= _VCP_MAX)
            & ((rs20 > 0.0) | hot)
        )
        if int(eligible.sum()) < _MIN_NAMES:
            eligible = np.isfinite(score) & (r60 > 0.0) & (prox >= _PROX_MIN) & (vcp >= _VCP_MIN)
        if int(eligible.sum()) < _MIN_NAMES:
            return []

        symbol = symbol[eligible]
        r20 = r20[eligible]
        r60 = r60[eligible]
        rs20 = rs20[eligible]
        rs60 = rs60[eligible]
        vcp = vcp[eligible]
        prox = prox[eligible]
        vol10 = vol10[eligible]
        near_limit = near_limit[eligible]
        score = score[eligible]
        industry = [industry[i] for i in np.flatnonzero(eligible)]
        board = [board[i] for i in np.flatnonzero(eligible)]
        float_cap = float_cap[eligible]
        order = np.lexsort((symbol, -score))
        rank = np.empty(score.shape[0], dtype=np.int64)
        rank[order] = np.arange(1, score.shape[0] + 1)

        held = {
            name
            for name, weight in (current_weights or {}).items()
            if isinstance(weight, (int, float)) and float(weight) > 1e-4
        }
        cap = _IND_CAP if use_cap else None
        chosen = _pick_names(
            order=order,
            rank=rank,
            symbol=symbol,
            industry=industry,
            near_limit=near_limit,
            held=held,
            top_n=top_n,
            keep_limit=top_n + rank_buffer,
            cap=cap,
        )
        if len(chosen) < _MIN_NAMES:
            return []

        picked = np.asarray(chosen, dtype=np.int64)
        each = min(gross / float(picked.shape[0]), _MAX_WEIGHT)
        if each <= 0.0:
            return []
        alloc = np.full(picked.shape[0], each, dtype=np.float64)
        if float(alloc.sum()) > 1.0:
            alloc /= float(alloc.sum())

        regime_flag = 1.0 if gross < _GROSS_FULL - 1e-9 else 0.0
        targets: list[TargetAllocation] = []
        for position, idx in enumerate(picked.tolist()):
            weight = float(alloc[position])
            if weight <= 0.0:
                continue
            cap_value = float(float_cap[idx]) if np.isfinite(float_cap[idx]) else 0.0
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
                        "rs20": float(rs20[idx]),
                        "rs60": float(rs60[idx]),
                        "r20": float(r20[idx]),
                        "r60": float(r60[idx]),
                        "vcp": float(vcp[idx]),
                        "prox": float(prox[idx]),
                        "vol10": float(vol10[idx]),
                        "float_mcap": cap_value,
                        "breadth": float(breadth),
                        "gross": float(gross),
                        "rank": float(rank[idx]),
                        "regime": regime_flag,
                    },
                    rationale="行业相对强度领先且波动收缩，贴近60日高点",
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets


def _relative_strength(
    r20: np.ndarray,
    r60: np.ndarray,
    industry: list[str],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, bool]:
    """Return RS20, RS60, hot-sector mask, and whether a per-industry cap is meaningful."""
    market20 = float(np.median(r20))
    market60 = float(np.median(r60))
    peers: dict[str, list[int]] = {}
    for idx, key in enumerate(industry):
        if not key:
            continue
        peers.setdefault(key, []).append(idx)
    real = [key for key, members in peers.items() if len(members) >= _MIN_INDUSTRY_PEERS]
    use_industry = len(real) >= _MIN_REAL_INDUSTRIES
    med20 = np.full(r20.shape[0], market20, dtype=np.float64)
    med60 = np.full(r60.shape[0], market60, dtype=np.float64)
    if use_industry:
        for key in real:
            members = peers[key]
            med20[members] = float(np.median(r20[members]))
            med60[members] = float(np.median(r60[members]))
    rs20 = r20 - med20
    rs60 = r60 - med60
    hot = np.zeros(r20.shape[0], dtype=bool)
    if use_industry:
        for key in real:
            members = peers[key]
            sector_hot = med20[members[0]] > market20 and med60[members[0]] > market60
            if sector_hot:
                hot[members] = True
    return rs20, rs60, hot, use_industry


def _pick_names(
    *,
    order: np.ndarray,
    rank: np.ndarray,
    symbol: np.ndarray,
    industry: list[str],
    near_limit: np.ndarray,
    held: set[str],
    top_n: int,
    keep_limit: int,
    cap: int | None,
) -> list[int]:
    chosen: list[int] = []
    chosen_set: set[int] = set()
    counts: dict[str, int] = {}

    def _fits(idx: int) -> bool:
        if cap is None:
            return True
        key = industry[idx] or "__unclassified__"
        return counts.get(key, 0) < cap

    def _take(idx: int) -> None:
        chosen.append(idx)
        chosen_set.add(idx)
        if cap is not None:
            key = industry[idx] or "__unclassified__"
            counts[key] = counts.get(key, 0) + 1

    for idx in order:
        if len(chosen) >= top_n:
            break
        pos = int(idx)
        if symbol[pos] in held and int(rank[pos]) <= keep_limit and _fits(pos):
            _take(pos)
    for idx in order:
        if len(chosen) >= top_n:
            break
        pos = int(idx)
        if pos in chosen_set or bool(near_limit[pos]) or not _fits(pos):
            continue
        _take(pos)
    return chosen


__all__ = ["StockIndustryRsVcpStrategy"]
