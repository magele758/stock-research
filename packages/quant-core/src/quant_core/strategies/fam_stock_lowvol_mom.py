"""CSI300+CSI500 defensive beta with residual reversal.

Signal uses only rows with ``trade_date <= as_of_date``. The audit simulator
fills targets on the next session. Factor windows and blend weights are fixed
so qualification perturbs only the three portfolio knobs.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

# Fixed causal windows (trading rows, not perturbed).
_MOM_LONG = 60
_MOM_SKIP = 5
_BETA_WIN = 60
_IVOL_WIN = 20
_LIQ_WIN = 20
_TAIL = _BETA_WIN + 30
_LIMIT_MAIN = 0.075
_LIMIT_GROWTH = 0.14
_GUARD_MAIN = 0.095
_GUARD_GROWTH = 0.19
_MAX_WEIGHT = 0.10
_GROSS = 0.98
_LIQ_MIN = 80_000_000.0
_MIN_NAMES = 30
_W_BETA = 0.35
_W_IVOL = 0.35
_W_REV = 0.20
_W_CV = 0.10

_NEEDED = [
    "symbol",
    "trade_date",
    "close",
    "pre_close",
    "adj_factor",
    "volume_shares",
    "amount_ccy",
    "board",
    "is_st",
    "is_suspended",
]


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _robust_z(values: np.ndarray) -> np.ndarray:
    """Cross-sectional robust z-score, clipped to ±3. Non-finite inputs stay 0."""
    out = np.zeros(values.shape[0], dtype=np.float64)
    mask = np.isfinite(values)
    if int(mask.sum()) < _MIN_NAMES:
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
    )
    frame = frame.with_columns(
        (pl.col("adj") / pl.col("adj").shift(1).over("symbol") - 1.0).alias("ret"),
    )
    # Equal-weight market inside the causal tail. industry_l1 is unclassified.
    frame = frame.with_columns(pl.col("ret").mean().over("trade_date").alias("mkt"))
    frame = frame.with_columns((pl.col("ret") - pl.col("mkt")).alias("resid"))
    frame = frame.with_columns(
        pl.col("resid").rolling_std(window_size=_IVOL_WIN, min_samples=_IVOL_WIN).over("symbol").alias("ivol20"),
        pl.when(pl.col("adj").shift(_MOM_LONG).over("symbol") > 0)
        .then(pl.col("adj").shift(_MOM_SKIP).over("symbol") / pl.col("adj").shift(_MOM_LONG).over("symbol") - 1.0)
        .otherwise(None)
        .alias("mom60"),
        pl.col("amount_ccy").rolling_mean(window_size=_LIQ_WIN, min_samples=_LIQ_WIN).over("symbol").alias("amt20"),
        pl.col("amount_ccy").rolling_std(window_size=_LIQ_WIN, min_samples=_LIQ_WIN).over("symbol").alias("amt_std"),
        (pl.col("ret") * pl.col("mkt")).rolling_mean(window_size=_BETA_WIN, min_samples=_BETA_WIN).over("symbol").alias("rm"),
        pl.col("ret").rolling_mean(window_size=_BETA_WIN, min_samples=_BETA_WIN).over("symbol").alias("rmu"),
        pl.col("mkt").rolling_mean(window_size=_BETA_WIN, min_samples=_BETA_WIN).over("symbol").alias("mmu"),
        (pl.col("mkt") ** 2).rolling_mean(window_size=_BETA_WIN, min_samples=_BETA_WIN).over("symbol").alias("m2"),
    )
    return frame.with_columns(
        pl.when((pl.col("m2") - pl.col("mmu") ** 2) > 1e-8)
        .then((pl.col("rm") - pl.col("rmu") * pl.col("mmu")) / (pl.col("m2") - pl.col("mmu") ** 2))
        .otherwise(None)
        .alias("beta60"),
        pl.when(pl.col("amt20") > 0).then(pl.col("amt_std") / pl.col("amt20")).otherwise(None).alias("amt_cv"),
        pl.when(pl.col("board").is_in(["STAR", "CHINEXT"]))
        .then(pl.col("raw_ret") >= _LIMIT_GROWTH)
        .otherwise(pl.col("raw_ret") >= _LIMIT_MAIN)
        .fill_null(True)
        .alias("near_limit"),
    )


def _guard_for(board: str) -> float:
    if board in {"STAR", "CHINEXT"}:
        return _GUARD_GROWTH
    return _GUARD_MAIN


class StockLowVolMomentumStrategy(CausalStrategy):
    """Equal-weight defensive-beta basket on liquid A-share names."""

    strategy_id = "strat_05_stk_lowvol_mom"
    name = "A股防御beta与中期反转"
    family = "s05_stk_lowvol_mom"
    description = (
        "流动性合格的沪深300与中证500股票上，用60日市场beta、低20日特质波动、"
        "跳过近端的60日反转和成交额稳定度做截面得分。十日等权调仓，排名缓冲压低换手。"
    )
    universe_id = "CN_ALL"
    asset_class = "CN_STOCK"
    granularity = "1d"
    rebalance_cadence = "10D"
    indicator_summary = """
买入：信号日收盘生成目标，下一交易日开盘成交。剔除ST、停牌、成交量小于等于0。
买入：剔除涨停附近，主板收盘涨幅大于等于7.5%，创业板或科创板大于等于14%。已持仓且仍在排名缓冲内的不因涨停附近被换出。
买入：近20个交易日平均成交额不低于8000万元。
买入：复权价 P=close*adj_factor。市场收益为当日截面等权平均。beta60=Cov(r,mkt)/Var(mkt)，窗口60。
买入：特质波动为 r-mkt 的20日标准差，取负。中期反转取负的 R(60,5)=P(t-5)/P(t-60)-1。
买入：成交额稳定度取负的20日成交额变异系数。行业字段全部为未分类，不对行业中性化。
买入：四个因子只在信号日可交易截面上做稳健z分数（中位数/MAD，截断±3）。
买入：S=0.35*z(beta60)+0.35*z(-ivol20)+0.20*z(-R60,5)+0.10*z(-amt_cv)。
买入：按得分取前60名等权，权重和0.98，单票不超过10%。已持仓且排名仍在前80名内的优先保留。
买入：次日开盘相对前收，主板高开超过9.5%、创业板或科创板超过19%的委托放弃。不设止损，不做市场降仓。
卖出：十日调仓日排名掉出前80，或变为ST、停牌、无量、20日均成交额低于8000万。
""".strip()
    execution_rules = (
        "T日收盘出信号，T+1开盘成交；涨停或高开超过板块limit_guard不买；跌停卖单顺延。"
        "无止损。费用由审计回测统一计提。"
    )
    math_derivation = (
        "P=C*A; r=P_t/P_{t-1}-1; mkt=mean_i(r); "
        "beta60=Cov_60(r,mkt)/Var_60(mkt); ivol20=stdev_20(r-mkt); "
        "R(60,5)=P_{t-5}/P_{t-60}-1; amt_cv=stdev_20(Amt)/mean_20(Amt); "
        "z=clip((x-median)/(1.4826*MAD),-3,3); "
        "S=0.35*z(beta60)+0.35*z(-ivol20)+0.20*z(-R)+0.10*z(-amt_cv); "
        "top 60 equal weight, rank buffer 20, sum w=0.98, w_i<=0.10."
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_n": 60,
            "rank_buffer": 20,
            "rebalance_every_n_days": 10,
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
        if hist.is_empty():
            return []
        missing = [name for name in _NEEDED if name not in hist.columns]
        if missing:
            return []

        as_of = _as_date(as_of_date)
        dates = hist.get_column("trade_date").unique().sort()
        if dates.len() > _TAIL:
            cutoff = dates.slice(dates.len() - _TAIL, 1).item()
            hist = hist.filter(pl.col("trade_date") >= cutoff)
        feat = _feature_frame(hist.select(_NEEDED))
        snap = feat.filter(pl.col("trade_date") == as_of)
        if snap.is_empty():
            return []

        tradable = (
            ~pl.col("is_st").fill_null(True)
            & ~pl.col("is_suspended").fill_null(True)
            & (pl.col("volume_shares").fill_null(0) > 0)
            & pl.col("amt20").is_not_null()
            & (pl.col("amt20") >= _LIQ_MIN)
            & pl.col("beta60").is_not_null()
            & pl.col("ivol20").is_not_null()
            & (pl.col("ivol20") > 0)
            & pl.col("mom60").is_not_null()
            & pl.col("amt_cv").is_not_null()
        )
        scored = snap.filter(tradable)
        if scored.height < _MIN_NAMES:
            return []

        params = self.params
        top_n = max(int(params.get("top_n", 60)), 1)
        rank_buffer = max(int(params.get("rank_buffer", 20)), 0)

        symbol = scored.get_column("symbol").to_numpy()
        beta = scored.get_column("beta60").to_numpy().astype(np.float64)
        ivol = scored.get_column("ivol20").to_numpy().astype(np.float64)
        mom = scored.get_column("mom60").to_numpy().astype(np.float64)
        amt_cv = scored.get_column("amt_cv").to_numpy().astype(np.float64)
        near_limit = scored.get_column("near_limit").to_numpy().astype(bool)
        board = scored.get_column("board").to_numpy()
        z_beta = _robust_z(beta)
        z_ivol = _robust_z(-ivol)
        z_rev = _robust_z(-mom)
        z_cv = _robust_z(-amt_cv)
        score = _W_BETA * z_beta + _W_IVOL * z_ivol + _W_REV * z_rev + _W_CV * z_cv

        eligible = np.isfinite(score) & np.isfinite(beta) & np.isfinite(ivol) & np.isfinite(mom) & np.isfinite(amt_cv)
        if int(eligible.sum()) < _MIN_NAMES:
            return []

        symbol = symbol[eligible]
        beta = beta[eligible]
        ivol = ivol[eligible]
        mom = mom[eligible]
        amt_cv = amt_cv[eligible]
        near_limit = near_limit[eligible]
        board = board[eligible]
        score = score[eligible]
        order = np.lexsort((symbol, -score))
        rank = np.empty(score.shape[0], dtype=np.int64)
        rank[order] = np.arange(1, score.shape[0] + 1)

        held = {
            name
            for name, weight in (current_weights or {}).items()
            if isinstance(weight, (int, float)) and float(weight) > 1e-4
        }
        keep_limit = top_n + rank_buffer
        chosen: list[int] = []
        chosen_set: set[int] = set()
        for idx in order:
            if len(chosen) >= top_n:
                break
            if symbol[idx] in held and int(rank[idx]) <= keep_limit:
                chosen.append(int(idx))
                chosen_set.add(int(idx))
        for idx in order:
            if len(chosen) >= top_n:
                break
            if int(idx) in chosen_set or bool(near_limit[idx]):
                continue
            chosen.append(int(idx))
            chosen_set.add(int(idx))
        if len(chosen) < 8:
            return []

        picked = np.asarray(chosen, dtype=np.int64)
        each = min(_GROSS / float(picked.shape[0]), _MAX_WEIGHT)
        if each <= 0.0:
            return []

        targets: list[TargetAllocation] = []
        for idx in picked.tolist():
            targets.append(
                TargetAllocation(
                    symbol=str(symbol[idx]),
                    target_weight=float(each),
                    asset_type="STOCK",
                    score=float(score[idx]),
                    limit_guard_pct=_guard_for(str(board[idx])),
                    indicators={
                        "score": float(score[idx]),
                        "beta60": float(beta[idx]),
                        "ivol20": float(ivol[idx]),
                        "mom60": float(mom[idx]),
                        "amt_cv": float(amt_cv[idx]),
                        "rank": float(rank[idx]),
                        "gross": float(each * picked.shape[0]),
                    },
                    rationale="防御beta与中期反转得分入选，十日调仓执行",
                )
            )
        targets.sort(key=lambda item: item.symbol)
        return targets


__all__ = ["StockLowVolMomentumStrategy"]
