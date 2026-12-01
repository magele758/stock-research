"""Four-canary ETF breadth, shrinkage HRP, and a trend-gated duration ladder."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np
import polars as pl
from scipy.cluster.hierarchy import leaves_list, linkage
from scipy.spatial.distance import squareform
from sklearn.covariance import ledoit_wolf

from .base import CausalStrategy, TargetAllocation

_BOND = "ETF_BOND"
_DIVIDEND = "ETF_DIVIDEND"
_COMMODITY = "ETF_COMMODITY"
_CROSS_BORDER = "ETF_CROSS_BORDER"
_OFFENSE = ("ETF_BROAD", "ETF_SECTOR", _DIVIDEND, _CROSS_BORDER, _COMMODITY)
_CANARIES = (
    ("ETF_BROAD", ("510300.SH",), ("沪深300",)),
    (_CROSS_BORDER, ("513180.SH", "513050.SH"), ("恒生", "港股")),
    (_CROSS_BORDER, ("159941.SZ", "513100.SH"), ("纳指", "纳斯达克")),
    (_BOND, ("511260.SH", "511010.SH"), ("国债", "政金债")),
)
_OFFENSIVE_FRACTIONS = (1.0, 0.70, 0.40, 0.15, 0.0)
_LADDER = ("511360.SH", "511010.SH", "511260.SH", "511090.SH", "511520.SH")
_LADDER_SHARES = (0.20, 0.10, 0.15, 0.40, 0.15)
_LADDER_RISK_ON = (0.45, 0.10, 0.15, 0.15, 0.15)
_LOW_VOL_DIVIDENDS = ("512890.SH", "515450.SH")
_COMMODITY_CAP = 0.25
_GROSS_CAP = 0.985
_MIN_AMOUNT = 30e6
_FAST_LAGS = np.array([21, 42, 63, 126])
_FAST_WEIGHTS = np.array([12.0, 6.0, 4.0, 2.0])
_FULL_LAGS = np.array([21, 63, 126, 252])
_FULL_WEIGHTS = np.array([12.0, 4.0, 2.0, 1.0])


def _weighted_momentum(
    prices: np.ndarray, lags: np.ndarray, weights: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    lagged = prices[-1 - lags]
    present = np.isfinite(lagged)
    total = weights @ present
    weighted = np.nansum(weights[:, None] * (prices[-1] / lagged - 1.0), axis=0)
    return np.divide(weighted, total, out=np.full_like(weighted, np.nan), where=total > 0), present.all(
        axis=0
    )


@dataclass(slots=True)
class _Signals:
    session: int
    symbols: list[str]
    names: list[str]
    industries: np.ndarray
    adv: np.ndarray
    buyable: np.ndarray
    canary_ready: np.ndarray
    momentum: np.ndarray
    ret21: np.ndarray
    ret63: np.ndarray
    sma21: np.ndarray
    sma63: np.ndarray
    fast_trend: np.ndarray
    duration_trend: np.ndarray
    drawdown: np.ndarray
    sigma10: np.ndarray
    sigma60: np.ndarray
    returns: np.ndarray


def _signals(bars: pl.DataFrame, as_of_date: date) -> _Signals | None:
    etf = pl.col("asset_type") == "ETF"
    history = (
        bars.lazy()
        .filter(etf)
        .select(
            "symbol",
            "trade_date",
            (pl.col("close") * pl.col("adj_factor")).alias("adj_close"),
            pl.col("amount_ccy").fill_null(0.0),
        )
        .collect()
    )
    days = history["trade_date"].unique().sort()
    if len(days) < 22 or days[-1] != as_of_date:
        return None
    session = len(days) - 1
    days = days.tail(253)
    today_columns = (
        "symbol",
        "industry_l1",
        "close",
        "up_limit",
        "is_suspended",
        "is_st",
    )
    if "name" in bars.columns:
        today_columns = (*today_columns, "name")
    today = (
        bars.lazy()
        .filter(etf & (pl.col("trade_date") == as_of_date))
        .select(today_columns)
        .sort("symbol")
        .collect()
    )
    if today["symbol"].n_unique() != today.height:
        return None
    history = (
        history.filter(pl.col("trade_date") >= days[0])
        .with_columns(pl.col("trade_date").cast(pl.Int32))
        .join(today.select("symbol").with_row_index("asset"), on="symbol", how="inner")
    )
    day_index = np.searchsorted(days.cast(pl.Int32).to_numpy(), history["trade_date"].to_numpy())
    day_index += 253 - len(days)
    asset_index = history["asset"].to_numpy()
    prices = np.full((253, today.height), np.nan)
    prices[day_index, asset_index] = history["adj_close"].to_numpy()
    prices[~np.isfinite(prices) | (prices <= 0)] = np.nan
    amounts = np.full((20, today.height), np.nan)
    recent = day_index >= 233
    amounts[day_index[recent] - 233, asset_index[recent]] = history["amount_ccy"].to_numpy()[recent]
    adv = amounts.mean(axis=0)
    returns = prices[-60:] / prices[-61:-1] - 1.0
    squared = np.square(returns)
    sigma10 = np.sqrt(252 * squared[-10:].mean(axis=0))
    sigma60 = np.sqrt(252 * squared.mean(axis=0))
    latest = prices[-1]
    fast, fast_ready = _weighted_momentum(prices, _FAST_LAGS, _FAST_WEIGHTS)
    full, full_ready = _weighted_momentum(prices, _FULL_LAGS, _FULL_WEIGHTS)
    momentum = np.where(full_ready, full, fast)
    observable = (
        today.select((~pl.col("is_suspended") & ~pl.col("is_st")).fill_null(False)).to_series().to_numpy()
    )
    buyable = (
        today.select(
            (pl.col("up_limit").is_finite() & (pl.col("close") < 0.995 * pl.col("up_limit"))).fill_null(False)
        )
        .to_series()
        .to_numpy()
    )
    ret21 = latest / prices[-22] - 1.0
    sma63 = latest / prices[-63:].mean(axis=0) - 1.0
    observable = observable & np.isfinite(adv) & (adv >= _MIN_AMOUNT) & np.isfinite(ret21)
    return _Signals(
        session=session,
        symbols=today["symbol"].to_list(),
        names=today["name"].fill_null("").to_list() if "name" in today.columns else [""] * today.height,
        industries=today["industry_l1"].to_numpy(),
        adv=adv,
        buyable=observable & buyable,
        canary_ready=observable & (fast_ready | full_ready) & np.isfinite(sma63),
        momentum=momentum,
        ret21=ret21,
        ret63=latest / prices[-64] - 1.0,
        sma21=latest / prices[-21:].mean(axis=0) - 1.0,
        sma63=sma63,
        fast_trend=prices[-5:].mean(axis=0) / prices[-30:].mean(axis=0) - 1.0,
        duration_trend=prices[-10:].mean(axis=0) / prices[-60:].mean(axis=0) - 1.0,
        drawdown=latest / prices[-15:].max(axis=0) - 1.0,
        sigma10=sigma10,
        sigma60=sigma60,
        returns=returns,
    )


def _resolve_canaries(s: _Signals, indexes: dict[str, int]) -> list[int | None]:
    choices: list[int | None] = []
    for industry, preferred, patterns in _CANARIES:
        pool = s.canary_ready & (s.industries == industry)
        choice = next(
            (
                i
                for symbol in preferred
                if (i := indexes.get(symbol)) is not None and pool[i] and i not in choices
            ),
            None,
        )
        if choice is None:
            named = (
                i
                for i in np.flatnonzero(pool)
                if i not in choices and any(term in s.names[i] for term in patterns)
            )
            choice = max(named, key=lambda i: s.adv[i], default=None)
        choices.append(choice)
    return choices


def _select_offense(
    s: _Signals, eligible: np.ndarray, score: np.ndarray, held: np.ndarray, top_k: int
) -> np.ndarray:
    ranks = np.flatnonzero(eligible)
    ranks = ranks[np.argsort(-score[ranks] * (1.0 + 0.25 * (held[ranks] > 0)), kind="stable")]
    centered = s.returns[:, ranks] - s.returns[:, ranks].mean(axis=0)
    z = centered / np.maximum(np.linalg.norm(centered, axis=0), 1e-12)
    selected: list[int] = []
    groups: dict[str, int] = {}
    for j, i in enumerate(ranks):
        group = s.industries[i]
        if groups.get(group, 0) >= 2 or np.any(z[:, selected].T @ z[:, j] > 0.87):
            continue
        selected.append(j)
        groups[group] = groups.get(group, 0) + 1
        if len(selected) == top_k:
            break
    return ranks[selected]


def _hrp(covariance: np.ndarray) -> np.ndarray:
    weights = np.ones(len(covariance))
    if len(weights) == 1:
        return weights
    deviation = np.sqrt(covariance.diagonal())
    correlation = np.clip(covariance / np.outer(deviation, deviation), -1.0, 1.0)
    distance = np.sqrt((1.0 - correlation) / 2.0)
    order = leaves_list(linkage(squareform(distance, checks=False), method="single"))

    def cluster_variance(indices: np.ndarray) -> float:
        block = covariance[np.ix_(indices, indices)]
        inverse = 1.0 / block.diagonal()
        inverse /= inverse.sum()
        return float(inverse @ block @ inverse)

    def bisect(indices: np.ndarray) -> None:
        if len(indices) < 2:
            return
        left, right = np.split(indices, [len(indices) // 2])
        left_var, right_var = cluster_variance(left), cluster_variance(right)
        total = left_var + right_var
        weights[left] *= right_var / total
        weights[right] *= left_var / total
        bisect(left)
        bisect(right)

    bisect(order)
    return weights


def _duration_ladder(
    s: _Signals,
    indexes: dict[str, int],
    held: np.ndarray,
    scheduled: bool,
    brake: np.ndarray,
    vol: np.ndarray,
    budget: float,
    dividend_share: float,
    market: int | None,
) -> np.ndarray:
    weights = np.zeros_like(held)
    short = indexes.get(_LADDER[0])
    if short is not None and s.industries[short] != _BOND:
        short = None
    short_trend = max(0.0, float(s.sma21[short])) if short is not None else 0.0
    if market is not None and s.fast_trend[market] > 0:
        dividend = max(
            (
                i
                for symbol in _LOW_VOL_DIVIDENDS
                if (i := indexes.get(symbol)) is not None
                and s.industries[i] == _DIVIDEND
                and s.buyable[i]
                and s.ret21[i] > 0
                and s.sma21[i] > short_trend
                and np.isfinite(vol[i])
                and brake[i] > 0
                and (scheduled or held[i] > 0)
            ),
            key=lambda i: s.sma21[i] / max(vol[i], 0.06),
            default=None,
        )
        if dividend is not None:
            weights[dividend] = budget * dividend_share * brake[dividend]
            budget -= weights[dividend]

    short_ready = short is not None and s.buyable[short] and s.momentum[short] > 0
    shares = _LADDER_RISK_ON if market is not None and s.sma63[market] > 0 else _LADDER_SHARES
    for symbol, fraction in zip(_LADDER, shares, strict=True):
        i = indexes.get(symbol)
        if (
            i is not None
            and s.industries[i] == _BOND
            and s.buyable[i]
            and s.momentum[i] > 0
            and (i == short or (s.duration_trend[i] > short_trend and (scheduled or held[i] > 0)))
        ):
            weights[i] = budget * fraction
        elif short_ready:
            weights[short] += budget * fraction
    return weights


class V5R2BaaHrpStrategy(CausalStrategy):
    strategy_id = "strat_v5_r2_baa_hrp"
    name = "V5 R2 四金丝雀｜层次风险平价与国债久期梯"
    family = "fam_v5_r2_baa_hrp"
    description = "四类市场金丝雀控制进攻预算，以缩减协方差配置正趋势 ETF，剩余资金进入正趋势债券梯。"
    universe_id = "CN_ETF_LIQUID"
    asset_class = "CN_ETF"
    rebalance_cadence = "1d"
    indicator_summary = "复权 1236W/13612W、SMA63、20 日均成交额、10/60 日实现波动、15 日高点回撤。"
    execution_rules = "五日主调仓，每日复核金丝雀风险预算、商品上限及正趋势国债梯，次日成交。"
    math_derivation = (
        "P=C×adj_factor，M=Σa_h(P_t/P_{t−h}−1)/Σa_h。"
        "1236W 的 h=(21,42,63,126)，a=(12,6,4,2)，成熟后使用 13612W。"
        "坏金丝雀数 k 决定进攻上限=(1,.70,.40,.15,0)[k]。"
        "用 Ledoit–Wolf 缩减协方差、单链接和递归二分 HRP 配置进攻资产。"
        "10/60 日实现波动取较高值，15 日回撤限制单标的权重，商品合计上限 25%。"
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_k": 5,
            "rebalance_every_n_days": 5,
            "offensive_vol_target": 0.12,
            "commodity_vol_target": 0.21,
            "canary_deadband": 0.0025,
            "rank_vol_power": 1.15,
            "drawdown_brake": 0.06,
            "dividend_share": 0.06,
            "trade_band": 0.045,
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        return 0 <= idx < len(trading_dates)

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        bars = bars.filter(pl.col("trade_date") <= as_of_date)
        signals = _signals(bars, as_of_date)
        if signals is None:
            return []
        return self._allocate(signals, current_weights)

    def _allocate(self, s: _Signals, current_weights: dict[str, float] | None) -> list[TargetAllocation]:
        p = self.params
        holdings = current_weights or {}
        held = np.array([holdings.get(symbol, 0.0) for symbol in s.symbols])
        indexes = {symbol: i for i, symbol in enumerate(s.symbols)}
        deadband = max(0.0, float(p["canary_deadband"]))
        canaries = _resolve_canaries(s, indexes)
        broken = sum(i is None or s.momentum[i] <= -deadband or s.sma63[i] < 0 for i in canaries)
        cap = _GROSS_CAP * _OFFENSIVE_FRACTIONS[broken]
        vol = np.maximum(s.sigma10, s.sigma60)
        trend = 0.80 * s.momentum + 0.20 * s.ret63
        score = np.maximum(trend, 0.0) / np.maximum(s.sigma60, 0.06) ** float(p["rank_vol_power"])
        is_commodity = s.industries == _COMMODITY
        dip = max(1e-4, float(p["drawdown_brake"]))
        brake = np.nan_to_num(np.clip(2.0 + s.drawdown / dip, 0.0, 1.0), nan=0.0)
        off = np.isin(s.industries, _OFFENSE)
        for symbol in (*_LADDER, *_LOW_VOL_DIVIDENDS):
            if symbol in indexes:
                off[indexes[symbol]] = False
        eligible = (
            off
            & s.buyable
            & s.canary_ready
            & (s.momentum > 0)
            & (s.sma63 > 0)
            & (score > 0)
            & (brake > 0)
            & np.isfinite(vol)
        )
        weights = np.zeros_like(held)
        shrinkage = 0.0
        portfolio_vol = 0.0
        step = max(1, int(p["rebalance_every_n_days"]))
        scheduled = current_weights is None or s.session % step == 0
        if cap > 0:
            if scheduled:
                idx = _select_offense(s, eligible, score, held, max(1, int(p["top_k"])))
                if len(idx):
                    cov, shrinkage = ledoit_wolf(s.returns[:, idx])
                    cov.flat[:: len(idx) + 1] += max(1e-12, 1e-8 * cov.diagonal().mean())
                    allocation = _hrp(cov) * np.sqrt(score[idx] / np.max(score[idx]))
                    weights[idx] = cap * allocation / allocation.sum()
            else:
                weights[eligible] = held[eligible]
                weights *= min(1.0, cap / max(weights.sum(), 1e-12))

            weights = np.minimum(weights, 0.32 * brake)
            commodity_target = max(0.0, float(p["commodity_vol_target"]))
            commodity_vol = vol[is_commodity]
            vol_scale = np.divide(
                commodity_target,
                commodity_vol,
                out=np.ones_like(commodity_vol),
                where=commodity_vol > commodity_target,
            )
            weights[is_commodity] = np.minimum(
                weights[is_commodity],
                _COMMODITY_CAP * brake[is_commodity] * vol_scale,
            )
            weights[is_commodity] *= min(
                1.0, (_COMMODITY_CAP - 1e-12) / max(weights[is_commodity].sum(), 1e-12)
            )
            cross_border = s.industries == _CROSS_BORDER
            weights[cross_border] *= min(1.0, 0.35 / max(weights[cross_border].sum(), 1e-12))
            idx = np.flatnonzero(weights)
            if len(idx):
                squared = np.square(s.returns[:, idx] @ weights[idx])
                portfolio_vol = float(np.sqrt(252 * max(squared[-10:].mean(), squared.mean())))
                target = max(0.0, float(p["offensive_vol_target"]))
                weights *= min(1.0, target / max(portfolio_vol, 1e-12))

        offensive_weight = weights.sum()
        weights += _duration_ladder(
            s,
            indexes,
            held,
            scheduled,
            brake,
            vol,
            max(0.0, _GROSS_CAP - offensive_weight),
            float(np.clip(p["dividend_share"], 0.0, 0.20)),
            indexes.get("510300.SH", canaries[0]),
        )
        if (
            holdings
            and np.all((weights > 0) == (held > 0))
            and held.sum() <= 1.0
            and held[off].sum() <= cap
            and held[is_commodity].sum() <= _COMMODITY_CAP
            and np.abs(weights - held).sum() < float(p["trade_band"])
            and not np.any(held[off] > weights[off] + 1e-12)
        ):
            weights = held
            offensive_weight = held[off].sum()

        return [
            TargetAllocation(
                symbol=s.symbols[i],
                target_weight=float(weights[i]),
                asset_type="ETF",
                score=float(score[i] if off[i] else s.momentum[i]),
                limit_guard_pct=0.04,
                indicators={
                    "canaries_broken": float(broken),
                    "offense_budget": float(cap),
                    "offense_weight": float(offensive_weight),
                    "momentum": float(s.momentum[i]),
                    "drawdown15": float(s.drawdown[i]) if np.isfinite(s.drawdown[i]) else 0.0,
                    "adv20_ccy": float(s.adv[i]),
                    "sigma10": float(s.sigma10[i]) if np.isfinite(s.sigma10[i]) else 0.0,
                    "sigma60": float(s.sigma60[i]) if np.isfinite(s.sigma60[i]) else 0.0,
                    "offense_vol_before_scale": portfolio_vol,
                    "shrinkage": shrinkage,
                },
                rationale="四金丝雀分级与缩减协方差 HRP。" if off[i] else "正趋势防守久期梯。",
            )
            for i in np.flatnonzero(weights > 1e-8)
        ]


STRATEGY_CLASS = V5R2BaaHrpStrategy
