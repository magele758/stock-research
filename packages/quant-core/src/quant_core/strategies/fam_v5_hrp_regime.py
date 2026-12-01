"""Causal, two-sleeve hierarchical risk parity for mainland-listed ETFs."""

from datetime import date, timedelta
from typing import Any

import numpy as np
import polars as pl
from scipy.cluster.hierarchy import leaves_list, linkage
from scipy.signal import lfilter
from scipy.spatial.distance import squareform
from scipy.special import expit

from .base import CausalStrategy, TargetAllocation

_DEFENSIVE = ("ETF_BOND", "ETF_DIVIDEND")
_OFFENSIVE = ("ETF_BROAD", "ETF_SECTOR", "ETF_COMMODITY", "ETF_CROSS_BORDER")
_CANARIES = ("510300.SH", "510500.SH")  # 沪深300、中证500的场内代理
_COLUMNS = (
    "trade_date", "symbol", "industry_l1", "asset_type", "close", "adj_factor",
    "is_suspended", "is_st", "up_limit", "amount_ccy",
)


def _ledoit_wolf(returns: np.ndarray) -> tuple[np.ndarray, float]:
    """Ledoit–Wolf identity-target estimator, with a numerical variance floor."""
    x = returns - returns.mean(axis=0)
    n, p = x.shape
    sample = x.T @ x / n
    mu = np.trace(sample) / p
    target = mu * np.eye(p)
    delta = np.square(sample - target).sum()
    beta = (np.square(x).sum(axis=1) ** 2).mean() - np.square(sample).sum()
    shrink = float(np.clip(beta / (n * delta), 0.0, 1.0)) if delta > 0 else 0.0
    sigma = (1.0 - shrink) * sample + shrink * target
    sigma.flat[::p + 1] += max(1e-12, 1e-8 * mu)
    return sigma, shrink


def _hrp(sigma: np.ndarray) -> np.ndarray:
    if len(sigma) == 1:
        return np.ones(1)
    std = np.sqrt(sigma.diagonal())
    corr = np.clip(sigma / np.outer(std, std), -1.0, 1.0)
    distance = np.sqrt(np.maximum(0.0, (1.0 - corr) / 2.0))
    np.fill_diagonal(distance, 0.0)
    order = leaves_list(linkage(squareform(distance, checks=False), method="single"))
    weights = np.ones(len(order))

    def variance(indices: np.ndarray) -> float:
        block = sigma[np.ix_(indices, indices)]
        inv = 1.0 / block.diagonal()
        inv /= inv.sum()
        return float(inv @ block @ inv)

    def bisect(indices: np.ndarray) -> None:
        if len(indices) < 2:
            return
        left, right = np.split(indices, [len(indices) // 2])
        vl, vr = variance(left), variance(right)
        weights[left] *= vr / (vl + vr)
        weights[right] *= vl / (vl + vr)
        bisect(left)
        bisect(right)

    bisect(order)
    return weights


def _regime(log_prices: np.ndarray, trend_scale: float) -> tuple[float, float, float, float]:
    """Fixed transition matrix and proxy emission odds; no IS-wide fit or smoothing."""
    alpha = 2.0 / 61.0
    ema, _ = lfilter([alpha], [1.0, alpha - 1.0], np.exp(log_prices), axis=0,
                     zi=(1.0 - alpha) * np.exp(log_prices[:1]))
    trend = (np.exp(log_prices) / ema - 1.0).mean(axis=1)[20:]
    market = np.diff(log_prices, axis=0).mean(axis=1)
    windows = np.lib.stride_tricks.sliding_window_view(market, 20)
    vol = windows.std(axis=1)
    semi = np.sqrt(np.square(np.minimum(windows, 0.0)).mean(axis=1))
    stress = 0.5
    rank = 0.5
    for i in range(len(vol) - 20, len(vol)):
        prior = vol[:i]  # today's observation is not in its reference distribution
        rank = float(np.mean(prior < vol[i]) + 0.5 * np.mean(prior == vol[i]))
        log_lr = (-trend[i] / trend_scale + 1.0 * (rank - 0.5)
                  + 2.0 * (semi[i] / max(vol[i], 1e-8) - 0.70))
        prediction = 0.08 + 0.84 * stress
        stress = float(expit(np.log(prediction / (1.0 - prediction)) + np.clip(log_lr, -6, 6)))
    return stress, float(trend[-1]), rank, float(semi[-1] * np.sqrt(252))


class V5HrpRegimeEtfStrategy(CausalStrategy):
    strategy_id = "strat_v5_03_hrp_regime"
    name = "V5 多资产 ETF｜层次风险平价与双状态风控"
    family = "v5_hrp_regime"
    description = "以境内上市六类 ETF 构建攻守组合，用因果市场状态概率动态分配风险预算。"
    universe_id = "CN_ETF_LIQUID"
    asset_class = "CN_ETF"
    rebalance_cadence = "5D"
    indicator_summary = "复权收盘、20日均成交额、60日对数收益/夏普、双宽基EMA60偏离、实现波动历史分位及下行半波动。"
    execution_rules = (
        "调仓日收盘后筛选非停牌、非ST、收盘低于涨停价99.5%、20日均成交额不少于3000万元的ETF；"
        "按类别选40日正趋势的流动性代表，攻守袖套未使用的预算均保留现金。"
        "次交易日执行。"
    )
    math_derivation = (
        "Ledoit–Wolf (2004)：Σ=(1−λ)S+λtr(S)I/p，S=XᵀX/n，"
        "λ=clip((mean(||x_t||⁴)−||S||²_F)/(n||S−tr(S)I/p||²_F),0,1)。"
        "López de Prado (2016, 2018)：dᵢⱼ=√((1−ρᵢⱼ)/2)，单链接叶序对半递归，"
        "V_C=u_CᵀΣ_Cu_C、u_C∝1/diag(Σ_C)，左支α=1−V_L/(V_L+V_R)。"
        "Hamilton (1989) 启发的近似：q_t=0.08+0.84p_{t−1}，"
        "p_t=logistic(logit(q_t)+ℓ_t)；ℓ_t由趋势、波动分位和下行半波动构成。"
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "rebalance_every_n_days": 5,
            "min_history": 61,
            "trend_scale": 0.025,
            "offensive_vol_target": 0.08,
            "tilt_strength": 0.15,
        }

    def generate_targets(
        self, bars: pl.DataFrame, as_of_date: date, current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        bars = bars.filter(pl.col("trade_date") <= as_of_date)
        frame = bars.select(_COLUMNS).filter(
            (pl.col("trade_date") >= as_of_date - timedelta(days=192)) & (pl.col("asset_type") == "ETF")
        )
        days = frame["trade_date"].unique().sort().tail(90).to_numpy()
        if len(days) < 61 or days[-1].item() != as_of_date:
            return []
        frame = frame.filter(pl.col("trade_date") >= days[0].item()).sort("symbol", "trade_date")
        today = frame.filter(pl.col("trade_date") == as_of_date)
        symbols = today["symbol"].to_list()
        if len(set(symbols)) != len(symbols):
            return []
        # Date-aligned prices; gaps never become artificial flat days or multi-day returns.
        cols = {symbol: i for i, symbol in enumerate(symbols)}
        frame = frame.filter(pl.col("symbol").is_in(symbols))
        if frame.select(pl.struct("symbol", "trade_date").is_duplicated().any()).item():
            return []
        row = np.searchsorted(days, frame["trade_date"].to_numpy())
        col = np.searchsorted(symbols, frame["symbol"].to_numpy())
        prices = np.full((len(days), len(symbols)), np.nan)
        amounts = np.full_like(prices, np.nan)
        prices[row, col] = (frame["close"] * frame["adj_factor"]).to_numpy()
        amounts[row, col] = frame["amount_ccy"].to_numpy()
        log_prices = np.log(np.where(np.isfinite(prices) & (prices > 0), prices, np.nan))
        returns = np.diff(log_prices[-61:], axis=0)
        adv = amounts[-20:].mean(axis=0)
        valid = (today.select(
            (~pl.col("is_suspended") & ~pl.col("is_st")
             & (pl.col("close") < 0.995 * pl.col("up_limit"))).fill_null(False)
        ).to_series().to_numpy() & (adv >= 30e6) & np.isfinite(adv)
                 & np.isfinite(returns).all(axis=0))
        # If either proxy is absent/stale, use the Stress endpoint, not a synthetic market path.
        stress, trend, vol_rank, downside = 1.0, 0.0, 0.0, 0.0
        canaries_ready = False
        if all(s in cols for s in _CANARIES):
            proxy = log_prices[:, [cols[s] for s in _CANARIES]]
            complete = np.isfinite(proxy).all(axis=1)
            start = np.flatnonzero(~complete)
            proxy = proxy[(start[-1] + 1 if start.size else 0):]
            if len(proxy) >= 61:
                canaries_ready = True
                stress, trend, vol_rank, downside = _regime(proxy, max(1e-6, float(self.params["trend_scale"])))
        regime = "进攻" if stress < 1 / 3 else "防守" if stress > 2 / 3 else "中性"
        offensive_budget = 0.10 + 0.75 * (1.0 - stress)
        momentum = np.expm1(log_prices[-1] - log_prices[-41])
        scores = np.sqrt(252) * returns.mean(axis=0) / np.maximum(returns.std(axis=0), 1e-8)
        tags = np.asarray(today["industry_l1"].to_list(), dtype=object)
        out = []
        for defensive, groups, budget in (
            (True, _DEFENSIVE, 1.0 - offensive_budget), (False, _OFFENSIVE, offensive_budget),
        ):
            indices = []
            for group in groups:
                candidates = np.flatnonzero(valid & (tags == group) & (momentum > 0))
                # Two independent representatives per tag when available; ties follow symbol order.
                indices.extend(candidates[np.argsort(-adv[candidates], kind="stable")[:2]])
            if not indices:
                continue
            sigma, shrink = _ledoit_wolf(returns[:, indices])
            weights = _hrp(sigma)
            weights *= np.exp(np.clip(float(self.params["tilt_strength"]), 0.0, 0.3)
                              * np.clip(scores[indices], 0.0, 2.0))
            weights /= weights.sum()
            sleeve_vol = float(np.sqrt(252.0 * (weights @ sigma @ weights)))
            if not defensive:
                budget *= np.clip(float(self.params["offensive_vol_target"]) / sleeve_vol, 0.0, 1.0)
            for i, weight in zip(indices, budget * weights):
                if weight <= 0.0:
                    continue
                out.append(TargetAllocation(
                    symbol=symbols[i], target_weight=float(0.999 * weight), asset_type="ETF",
                    score=float(scores[i]),
                    indicators={
                        "adv20_ccy": float(adv[i]), "momentum40": float(momentum[i]),
                        "sharpe60": float(scores[i]), "shrinkage": shrink,
                        "stress_probability": stress, "benchmark_trend": trend,
                        "volatility_percentile": vol_rank, "downside_semivol_ann": downside,
                        "canaries_ready": float(canaries_ready), "sleeve_ann_vol": sleeve_vol,
                        "sleeve_budget": float(budget),
                    },
                    rationale=(f"{regime}状态（压力概率{stress:.1%}）；"
                               f"{'防御' if defensive else '进攻'}袖套，{tags[i]}流动性代表；"
                               f"40日趋势{momentum[i]:+.2%}，缩减协方差HRP与轻量夏普倾斜。"),
                ))
        return out


STRATEGY_CLASS = V5HrpRegimeEtfStrategy
