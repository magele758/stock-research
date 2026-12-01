"""日频 13612W 金丝雀宽度、跨资产风险预算与正动量避险。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_BOND = "ETF_BOND"
_DIVIDEND = "ETF_DIVIDEND"
_COMMODITY = "ETF_COMMODITY"
_OFFENSE = ("ETF_BROAD", "ETF_SECTOR", _DIVIDEND, "ETF_CROSS_BORDER", _COMMODITY)
_HORIZONS = np.array([21, 63, 126, 252])
_MOMENTUM_WEIGHTS = np.array([12.0, 4.0, 2.0, 1.0])
_VOL_SESSIONS = 20
_HISTORY_SESSIONS = 253
_MIN_SESSIONS = 65
_MIN_AMOUNT = 30e6
_EXPOSURE = 0.98
_EMA_DECAY = 1.0 - 2.0 / 61.0
_EMA_WEIGHTS = _EMA_DECAY ** np.arange(_HISTORY_SESSIONS)
_STOP_LOOKBACK = 20
_COMMODITY_MAX_WEIGHT = 0.28
_CANARIES = (
    ("ETF_BROAD", ("510300.SH",), ("沪深300",)),
    ("ETF_BROAD", ("510500.SH",), ("中证500",)),
    ("ETF_BROAD", ("159915.SZ",), ("创业板ETF", "创业板50")),
    ("ETF_CROSS_BORDER", ("159920.SZ", "513660.SH"), ("恒生ETF", "恒生指数", "恒生科技")),
    (_COMMODITY, ("518880.SH",), ("黄金ETF", "黄金9999", "上海金")),
    (_BOND, ("511090.SH", "511010.SH"), ("30年国债", "十年国债", "国债ETF")),
)
_DEFENSIVE = (
    (_BOND, ("511360.SH",), ("短融",)),
    (_BOND, ("511010.SH", "511260.SH"), ("十年国债", "国债ETF", "政金债", "国开债")),
    (_DIVIDEND, ("512890.SH", "515450.SH"), ("红利低波",)),
)


def _observations(hist: pl.DataFrame, as_of_date: date) -> pl.DataFrame:
    """取截至信号日的 ETF 历史，以及信号日可交易标记。"""
    valid_day = (pl.col("trade_date") == as_of_date) & ~pl.col("is_suspended") & ~pl.col("is_st")
    return (
        hist.lazy()
        .filter((pl.col("asset_type") == "ETF") & pl.col("industry_l1").is_in((*_OFFENSE, _BOND)))
        .select(
            "symbol",
            "trade_date",
            "name",
            "industry_l1",
            "amount_ccy",
            (pl.col("close") * pl.col("adj_factor")).alias("adj_close"),
            (pl.col("open") * pl.col("adj_factor")).alias("adj_open"),
            (pl.col("high") * pl.col("adj_factor")).alias("adj_high"),
            (pl.col("low") * pl.col("adj_factor")).alias("adj_low"),
            valid_day.alias("observed"),
            (valid_day & (pl.col("close") < pl.col("up_limit") * 0.995)).alias("buyable"),
        )
        .sort(["symbol", "trade_date"])
        .collect()
    )


def _representative(
    group: tuple[str, tuple[str, ...], tuple[str, ...]],
    symbols: list[str],
    names: list[str],
    industries: np.ndarray,
    eligible: np.ndarray,
    amount: np.ndarray,
) -> int | None:
    industry, preferred, patterns = group
    pool = np.flatnonzero(eligible & (industries == industry))
    for symbol in preferred:
        for i in pool:
            if symbols[i] == symbol:
                return int(i)
    candidates = [i for i in pool if any(word in names[i] for word in patterns)]
    if not candidates and industry == "ETF_CROSS_BORDER":
        candidates = pool.tolist()
    return int(max(candidates, key=lambda i: amount[i])) if candidates else None


def _momentum_and_ema(prices: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    present = np.isfinite(prices)
    lookbacks = prices[:, _HORIZONS]
    weighted_returns = (prices[:, :1] / lookbacks - 1.0) * _MOMENTUM_WEIGHTS
    momentum = 19.0 * np.nansum(weighted_returns, axis=1)
    momentum /= np.maximum(np.isfinite(lookbacks) @ _MOMENTUM_WEIGHTS, 1.0)
    ema = np.nansum(prices * _EMA_WEIGHTS, axis=1) / np.maximum(present @ _EMA_WEIGHTS, 1.0)
    return momentum, ema


class V5BaaCanaryStrategy(CausalStrategy):
    strategy_id = "strat_v5_01_baa_canary"
    name = "BAA 金丝雀宽度防御与 ETF 多资产轮动"
    family = "fam_v5_baa_canary"
    description = "用境内外股指、黄金及国债 ETF 的宽度预警分级切换，按风险调整动量选择进攻资产，以正动量债券及红利低波 ETF 防守。"
    universe_id = "CN_ETF_LIQUID"
    asset_class = "CN_ETF"
    rebalance_cadence = "5D"
    indicator_summary = (
        "复权 13612W 动量、EMA60 趋势、20 日年化波动率及日均成交额、"
        "进攻资产 20 日复权高点回撤，以及境内外股指、黄金和国债金丝雀预警宽度。"
    )
    execution_rules = (
        "每五个交易日常规调仓，日收盘检查金丝雀恶化与商品风险，次日按审计引擎成交。"
        "仅纳入当日有行情、未停牌、非 ST、"
        "收盘低于涨停价 99.5% 且 20 日均成交额至少 3000 万元的 ETF。"
        "预警为零时进攻，部分预警按比例转入短融、国债、红利低波，严重预警仅持正动量避险资产。"
        "进攻袖套限制类别集中度和总体风险，商品设波动上限与单标的止损，剩余预算留现金。"
    )
    math_derivation = (
        "Keller (2022, SSRN 4166845) 的 BAA 金丝雀，结合 Keller 与 Keuning (2017, SSRN 3002624；"
        "2018, SSRN 3212862) 的 VAA/DAA 宽度。P=C×adj_factor，"
        "M=19×Σ_{h∈H_t} a_h(P_t/P_{t−h}−1)/Σ_{h∈H_t}a_h，"
        "h=(21,63,126,252)，a=(12,4,2,1)，历史至少 65 个交易观察。"
        "EMA60=Σ_j (59/61)^j P_{t−j}/Σ_j (59/61)^j，j=0…min(n−1,252)。"
        "b=Σ_i 1[M_i<0 或 P_i<EMA60_i]，B=b/N，D=1[B≥q]+B×1[B<q]。"
        "σ_i=√252×std_{20}(P_t/P_{t−1}−1)，进攻得分 S=((1−λ)M+19λR_63)/max(σ_i,0.08)^p。"
        "袖套原始权重 v_i=(1/max(σ_i,σ_floor))/Σ_j(1/max(σ_j,σ_floor))，"
        "σ_p=√252×std_20(Σ_i v_i r_i)，进攻预算 0.98(1−D)×min(1,σ*/max(σ_p,0.01))。"
    )

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "top_k": 5,
            "severe_breadth": 0.65,
            "offensive_vol_target": 0.09,
            "commodity_stop_pct": 0.07,
            "commodity_vol_target": 0.15,
            "selection_buffer": 0.25,
            "weight_band": 0.025,
            "slow_rank_fraction": 0.20,
            "ranking_vol_power": 1.40,
            "rebalance_every_n_days": 5,
            "emergency_switch": "worsening",
        }

    def should_rebalance(self, trading_dates: list[date], idx: int) -> bool:
        return 0 <= idx < len(trading_dates)

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        market_dates = hist["trade_date"].unique().sort().to_numpy()
        session = len(market_dates) - 1
        step = max(1, int(self.params["rebalance_every_n_days"]))
        hist = _observations(hist, as_of_date)
        if hist.is_empty():
            return []

        # 254 个位置同时覆盖当日和前一日的 252 日动量。缺历史的位置以 NaN 遮罩。
        layout = hist.group_by("symbol", maintain_order=True).agg(pl.len().alias("size"))
        sizes = layout["size"].to_numpy().astype(np.intp)
        ends = np.cumsum(sizes) - 1
        if sizes.max() < _MIN_SESSIONS:
            return []
        offsets = np.arange(_HISTORY_SESSIONS + 1)
        positions = np.maximum(ends[:, None] - offsets, 0)
        prices = hist["adj_close"].to_numpy()[positions]
        prices[(offsets >= sizes[:, None]) | ~np.isfinite(prices) | (prices <= 0)] = np.nan
        latest = prices[:, 0]
        lookbacks = prices[:, _HORIZONS]
        available = np.isfinite(lookbacks)
        momentum, ema = _momentum_and_ema(prices[:, :_HISTORY_SESSIONS])
        returns = prices[:, :_VOL_SESSIONS] / prices[:, 1 : _VOL_SESSIONS + 1] - 1.0
        vol = np.std(returns, axis=1, ddof=1) * np.sqrt(252.0)
        amount = hist["amount_ccy"].fill_null(0).to_numpy()[positions[:, :_VOL_SESSIONS]].mean(axis=1)
        peak = np.fmax.reduce(hist["adj_high"].to_numpy()[positions[:, :_STOP_LOOKBACK]], axis=1)
        drawdown = np.divide(latest, peak, out=np.ones_like(latest), where=peak > 0) - 1.0
        rows = hist[ends.tolist()]
        symbols = rows["symbol"].to_list()
        names = rows["name"].fill_null("").to_list()
        industries = rows["industry_l1"].to_numpy()
        mature = (
            (sizes >= _MIN_SESSIONS)
            & available[:, 1]
            & np.isfinite(latest)
            & np.isfinite(vol)
            & np.isfinite(amount)
            & (amount >= _MIN_AMOUNT)
        )
        ohl = rows.select("adj_open", "adj_high", "adj_low").to_numpy()
        eligible = mature & rows["buyable"].fill_null(False).to_numpy()
        eligible &= np.all(np.isfinite(ohl) & (ohl > 0), axis=1)
        observable = mature & rows["observed"].fill_null(False).to_numpy()
        canaries = {
            i
            for group in _CANARIES
            if (i := _representative(group, symbols, names, industries, observable, amount)) is not None
        }
        warnings = sum(momentum[i] < 0 or latest[i] < ema[i] for i in canaries)
        breadth = warnings / len(canaries) if canaries else 1.0
        severe = float(np.clip(self.params["severe_breadth"], 0.2, 1.0))
        defense = 1.0 if breadth >= severe else breadth
        trend = np.divide(latest, ema, out=np.ones_like(latest), where=ema > 0) - 1.0
        holdings = current_weights or {}
        held = np.array([holdings.get(symbol, 0.0) > 0 for symbol in symbols])
        is_commodity = industries == _COMMODITY
        stop = float(self.params["commodity_stop_pct"])
        commodity_cap = (
            _COMMODITY_MAX_WEIGHT
            * (1 - defense)
            * np.minimum(
                1.0,
                float(self.params["commodity_vol_target"]) / np.maximum(vol, 0.01),
            )
        )
        check_only = current_weights is not None and session % step != 0 and as_of_date == market_dates[-1]
        emergency = False
        if check_only:
            prior_prices = prices[sorted(canaries), 1:]
            prior_m, prior_ema = _momentum_and_ema(prior_prices)
            prior_warning = (prior_m < 0) | (prior_prices[:, 0] < prior_ema)
            prior_breadth = float(prior_warning.mean()) if canaries else 1.0
            regime = 2 if breadth >= severe else int(breadth > 0)
            prior_regime = 2 if prior_breadth >= severe else int(prior_breadth > 0)
            mode = self.params["emergency_switch"]
            emergency = {
                "worsening": regime > prior_regime,
                "severe": regime == 2 and prior_regime != 2,
                "flips": regime != prior_regime,
            }[mode]
            emergency |= defense == 1 and np.any(held & ~np.isin(industries, (_BOND, _DIVIDEND)))
            check_only = not emergency

        result: list[TargetAllocation] = []

        def append(i: int, weight: float, score: float, defensive: bool) -> None:
            if not 0 < weight <= 1.0:
                return
            if check_only:
                reason = f"每日风控复核，金丝雀预警 {warnings}/{len(canaries)}，延续最近一次调仓"
            elif defensive:
                reason = f"金丝雀预警 {warnings}/{len(canaries)}，正动量避险；防守预算 {defense:.1%}"
            else:
                reason = (
                    f"金丝雀预警 {warnings}/{len(canaries)}，按风险调整动量入选；进攻预算 {1 - defense:.1%}"
                )
            if emergency:
                reason = f"金丝雀风险升级触发提前调仓。{reason}"
            commodity = is_commodity[i]
            if commodity:
                reason += "，商品波动限仓并设置单标的硬止损"
            result.append(
                TargetAllocation(
                    symbol=symbols[i],
                    target_weight=float(weight),
                    asset_type="ETF",
                    score=float(score),
                    stop_loss_pct=stop if commodity else None,
                    indicators={
                        "momentum_13612w": float(momentum[i]),
                        "ema60": float(ema[i]),
                        "ema60_distance": float(trend[i]),
                        "vol20_annualized": float(vol[i]),
                        "amount_ma20": float(amount[i]),
                        "drawdown_from_high20": float(drawdown[i]),
                        "canary_breadth": float(breadth),
                        "canary_count": float(len(canaries)),
                        "canary_warnings": float(warnings),
                        "defensive_budget_fraction": float(defense),
                        "emergency_rebalance": float(emergency),
                    },
                    rationale=reason,
                )
            )

        defensive: list[int] = []
        if defense > 0:
            safe = eligible & (momentum > 0)
            safe &= (industries != _DIVIDEND) | (trend > 0)
            for group in _DEFENSIVE:
                i = _representative(group, symbols, names, industries, safe & held, amount)
                if i is None:
                    i = _representative(group, symbols, names, industries, safe, amount)
                if i is not None and i not in defensive:
                    defensive.append(i)
            if defense == 1.0:
                remaining = safe & np.isin(industries, (_BOND, _DIVIDEND))
                conservative = (industries != _BOND) | np.array(
                    [any(word in name for word in ("国债", "政金债", "国开债", "短融")) for name in names]
                )
                if not any(industries[i] == _BOND for i in defensive):
                    pool = np.flatnonzero(remaining & conservative & (industries == _BOND))
                    if pool.size:
                        defensive.append(int(pool[np.argmax(amount[pool])]))
                if not any(industries[i] == _DIVIDEND for i in defensive):
                    pool = np.flatnonzero(remaining & (industries == _DIVIDEND))
                    if pool.size:
                        defensive.append(int(pool[np.argmax(momentum[pool] / np.maximum(vol[pool], 0.08))]))
            if defensive:
                inv_vol = 1.0 / np.maximum(vol[defensive], 0.003)
                inv_vol *= np.array([2.0 if "短融" in names[i] else 1.0 for i in defensive])
                weights = _EXPOSURE * defense * inv_vol / inv_vol.sum()
                for i, weight in zip(defensive, weights, strict=True):
                    append(i, weight, momentum[i], True)

        if check_only:
            # 常规调仓之间保持仓位，由金丝雀恶化和商品风控触发减仓。
            result.clear()
            for i in np.flatnonzero(eligible & held):
                in_defense = i in defensive
                if industries[i] == _BOND and momentum[i] <= 0:
                    continue
                if industries[i] == _DIVIDEND and (momentum[i] <= 0 or trend[i] <= 0):
                    continue
                if is_commodity[i] and drawdown[i] <= -stop:
                    continue
                weight = holdings[symbols[i]]
                if is_commodity[i]:
                    weight = min(weight, commodity_cap[i])
                append(i, weight, momentum[i], in_defense)
            total = sum(a.target_weight for a in result)
            return (
                [replace(a, target_weight=a.target_weight / total) for a in result] if total > 1 else result
            )

        selected: list[int] = []
        if defense < 1:
            risk = eligible & np.isin(industries, _OFFENSE) & (momentum > 0) & (trend > 0)
            risk &= ~is_commodity | (drawdown > -stop)
            recent_dates = hist["trade_date"].to_numpy()[positions[:, : _VOL_SESSIONS + 1]]
            risk &= np.all(recent_dates == market_dates[-(_VOL_SESSIONS + 1) :][::-1], axis=1)
            risk[defensive] = False
            cluster_counts: dict[str, int] = {}
            slow = float(self.params["slow_rank_fraction"])
            slow_momentum = latest / lookbacks[:, 1] - 1.0
            ranking_risk = np.maximum(vol, 0.08) ** float(self.params["ranking_vol_power"])
            score = ((1 - slow) * momentum + 19 * slow * slow_momentum) / ranking_risk
            rank_score = score + np.abs(score) * held * float(self.params["selection_buffer"])
            centered = returns - returns.mean(axis=1, keepdims=True)
            norms = np.linalg.norm(centered, axis=1, keepdims=True)
            standardized = np.divide(centered, norms, out=np.zeros_like(centered), where=norms > 0)
            top_k = max(1, int(self.params["top_k"]))
            for i in np.argsort(-rank_score, kind="stable"):
                cluster = industries[i]
                if not risk[i] or cluster_counts.get(cluster, 0) >= (1 if cluster == _COMMODITY else 2):
                    continue
                if selected and np.any(standardized[selected] @ standardized[i] >= 0.88):
                    continue
                selected.append(int(i))
                cluster_counts[cluster] = cluster_counts.get(cluster, 0) + 1
                if len(selected) == top_k:
                    break

            if selected:
                selected_vol = np.maximum(vol[selected], 0.08)
                inverse = 1.0 / selected_vol
                relative = inverse / inverse.sum()
                sigma = float(np.std(relative @ returns[selected], ddof=1) * np.sqrt(252.0))
                vol_scale = min(1.0, float(self.params["offensive_vol_target"]) / max(sigma, 0.01))
                weights = _EXPOSURE * (1 - defense) * vol_scale * relative
                for i, weight in zip(selected, weights, strict=True):
                    if is_commodity[i]:
                        brake = min(1.0, float(self.params["commodity_vol_target"]) / max(vol[i], 0.01))
                        weight = min(weight * brake, commodity_cap[i])
                    append(i, weight, score[i], False)

        if not current_weights or not result:
            return result
        target_by_symbol = {a.symbol: a.target_weight for a in result}
        if target_by_symbol.keys() != current_weights.keys():
            return result
        if any(is_commodity[i] and holdings[symbols[i]] > commodity_cap[i] for i in selected):
            return result
        band = float(self.params["weight_band"])
        if (
            sum(current_weights.values()) > 1
            or sum(abs(a.target_weight - current_weights[a.symbol]) for a in result) > band
        ):
            return result
        return [replace(a, target_weight=current_weights[a.symbol]) for a in result]


STRATEGY_CLASS = V5BaaCanaryStrategy
