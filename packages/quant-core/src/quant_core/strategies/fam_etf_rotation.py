"""A-share ETF multi-horizon risk-adjusted momentum rotation.

Signal at the close of ``as_of_date`` only. Every return, moving average,
volatility, and correlation uses ``adj_close = close * adj_factor``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from quant_core.strategies.base import CausalStrategy, TargetAllocation

_ANN = math.sqrt(252.0)
_LIQ_WINDOW = 20
_LIQ_MIN = 30_000_000.0
_MAX_SIGNAL_RET = 0.085
_VOL_FLOOR = 0.08
_MIN_VOL = 0.03
_CORR_CAP = 0.92
_INDUSTRY_CAP = 2
_THEME_STICK = 0.95
_WEIGHT_CAP = 0.35
_LIMIT_GUARD = 0.025
_INCUMBENT_WEIGHT = 0.005
_INDICATOR_SHORT = 20
_INDICATOR_LONG = 60


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _theme_key(name: str) -> str:
    head, sep, _tail = (name or "").partition("ETF")
    key = head.strip() if sep else ""
    return key or (name or "").strip()


@dataclass(frozen=True)
class _Candidate:
    symbol: str
    name: str
    industry: str
    theme: str
    score: float
    ret_20: float
    ret_60: float
    vol_20: float
    vol_size: float
    ma_ratio: float
    rets: np.ndarray


def _finite(value: float) -> bool:
    return bool(np.isfinite(value))


def _window_return(prices: np.ndarray, lookback: int) -> float | None:
    if prices.size < lookback + 1:
        return None
    base = float(prices[-1 - lookback])
    last = float(prices[-1])
    if base <= 0.0 or last <= 0.0:
        return None
    value = last / base - 1.0
    if not _finite(value):
        return None
    return value


def _window_vol(returns: np.ndarray, lookback: int) -> float | None:
    if returns.size < lookback:
        return None
    sample = returns[-lookback:]
    if sample.size < 2 or not np.isfinite(sample).all():
        return None
    value = float(np.std(sample, ddof=1) * _ANN)
    if not _finite(value):
        return None
    return value


def _path_r2(prices: np.ndarray, lookback: int) -> float:
    if prices.size < lookback:
        return 0.0
    sample = prices[-lookback:]
    if np.any(sample <= 0.0) or not np.isfinite(sample).all():
        return 0.0
    y = np.log(sample)
    x = np.arange(lookback, dtype=float)
    y = y - y.mean()
    x = x - x.mean()
    denom = math.sqrt(float((x * x).sum()) * float((y * y).sum()))
    if denom <= 1e-12:
        return 0.0
    corr = float((x * y).sum()) / denom
    if not _finite(corr):
        return 0.0
    return corr * corr


def _horizon_score(ret: float, lookback: int, vol: float) -> float:
    ann_ret = ret * 252.0 / float(lookback)
    return ann_ret / max(vol, _VOL_FLOOR)


def _corr_matrix(returns: list[np.ndarray]) -> np.ndarray:
    count = len(returns)
    corr = np.eye(count, dtype=float)
    if count < 2:
        return corr
    width = min(len(row) for row in returns)
    if width < 5:
        return corr
    mat = np.vstack([row[-width:] for row in returns])
    good = np.isfinite(mat).all(axis=1)
    idx = np.flatnonzero(good)
    if idx.size < 2:
        return corr
    sub = mat[idx]
    centered = sub - sub.mean(axis=1, keepdims=True)
    std = sub.std(axis=1, ddof=0)
    valid = std > 1e-12
    if int(valid.sum()) < 2:
        return corr
    keep = idx[valid]
    normed = centered[valid] / std[valid, None]
    block = (normed @ normed.T) / float(width)
    for i, left in enumerate(keep):
        for j, right in enumerate(keep):
            value = float(block[i, j])
            corr[left, right] = value if _finite(value) else 0.0
    return corr


def _cap_weights(vols: list[float]) -> np.ndarray:
    inv = np.array([1.0 / max(vol, _VOL_FLOOR) for vol in vols], dtype=float)
    weights = inv / inv.sum()
    cap = max(_WEIGHT_CAP, 1.0 / len(vols))
    for _ in range(len(vols)):
        over = weights > cap + 1e-12
        if not over.any():
            break
        excess = float((weights[over] - cap).sum())
        weights[over] = cap
        under = ~over
        if not under.any() or float(weights[under].sum()) <= 0.0:
            break
        weights[under] += excess * weights[under] / weights[under].sum()
    total = float(weights.sum())
    if total > 1.0:
        weights = weights / total
    return weights


def _blend_score(
    ret_s: float,
    ret_l: float,
    vol_s: float,
    vol_l: float,
    r2: float,
    short: int,
    long: int,
    short_mix: float,
    use_r2: bool,
) -> float:
    short_leg = _horizon_score(ret_s, short, vol_s)
    long_leg = _horizon_score(ret_l, long, vol_l)
    if use_r2:
        long_leg *= r2
    return short_mix * short_leg + (1.0 - short_mix) * long_leg


class EtfMomentumRotationStrategy(CausalStrategy):
    """Rotate liquid A-share ETFs by multi-horizon volatility-scaled momentum."""

    strategy_id = "strat_01_etf_mom_rot"
    name = "A股ETF多周期风险调整动量轮动"
    family = "fam_etf_rotation"
    description = (
        "在流动性合格的 A 股 ETF 上，用短窗与长窗的风险调整动量打分，"
        "经主题、行业与相关性去重后按波动倒数持有前排标的。"
        "债券与黄金走同一套得分；没有任何标的满足趋势过滤时转为现金。"
    )
    universe_id = "CN_ETF"
    asset_class = "CN_ETF"
    granularity = "1d"
    rebalance_cadence = "10D"
    indicator_summary = """
近20日复权收益 ret_20d_pct = (P_t / P_{t-20} - 1) × 100
近60日复权收益 ret_60d_pct = (P_t / P_{t-60} - 1) × 100
20日年化波动 vol_20d_ann = std(最近20个日复权收益, ddof=1) × sqrt(252)
动量得分 mom_score = λ·S_short + (1-λ)·S_long·ρ²；S_L = (R_L×252/L) / max(σ_L, 0.08)，ρ² 是长窗 log(P) 对时间的决定系数
均线比 ma_ratio = 复权收盘价 / 均线；大于 1 表示站上绝对趋势
买入：得分大于 0、站上均线、近20日日均成交额不低于 3000 万元、当日未停牌、涨幅不超过 8.5% 且未封涨停、年化波动不低于 3%，再经主题、行业与相关性去重后进入持仓
卖出：再平衡日不再入选则目标权重为 0。掉出条件是排名超出 K+缓冲、得分不大于 0、跌破均线，或流动性与涨幅约束失败。合格名单为空时整仓转为现金
""".strip()
    execution_rules = """
收盘产生目标权重，下一交易日按开盘价成交。开盘相对前收的涨幅超过 2.5% 时拒绝买单
同一主题（名称里 ETF 之前的字段）只留一只。在任持仓得分不低于该主题最优的 95% 时不换成更高分的孪生 ETF
每个 industry_l1 最多 2 只。与已选标的长窗日收益相关系数达到 0.92 的标的跳过
在任持仓若仍位于去重后的前 K+缓冲名则保留，空位只从前 K 名补入
权重为波动窗年化波动的倒数，下限 0.08。单名上限是 max(35%, 1/N)，合计归一且不超过 1
不设止盈，默认不设止损。债券与黄金没有单独袖子，和权益 ETF 用同一套得分
""".strip()
    math_derivation = """
P_t = close_t × adj_factor_t。只使用 trade_date 不晚于 as_of 的行。
R_L = P_t / P_{t-L} - 1
σ_L = std(r_{t-L+1..t}, ddof=1) × sqrt(252)
S_L = (R_L × 252 / L) / max(σ_L, 0.08)
ρ² 是 log(P) 对时间序号在长窗上的相关系数平方，用来惩罚不平滑的长趋势。
Score = λ·S_short + (1-λ)·S_long·ρ²。关闭 R² 时乘子为 1。λ = short_mix。
波动窗年化波动低于 3% 的现金类 ETF 不参与排序，避免低波动制造伪动量。
先按得分降序做主题去重，再施加行业上限与相关上限，然后用排名缓冲决定保留或换入，最后按 1/max(σ_vol, 0.08) 分配权重。
""".strip()

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {
            "rebalance_every_n_days": 10,
            "top_k": 5,
            "rank_buffer": 3,
            "mom_short_window": 20,
            "mom_long_window": 60,
            "vol_window": 20,
            "short_mix": 0.50,
            "ma_window": 20,
            "use_r2": True,
            "use_ma_filter": True,
        }

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        step = max(int(self.params.get("rebalance_every_n_days", 10)), 1)
        self.params["rebalance_every_n_days"] = step
        self.rebalance_cadence = f"{step}D"

    def generate_targets(
        self,
        bars: pl.DataFrame,
        as_of_date: date,
        current_weights: dict[str, float] | None = None,
    ) -> list[TargetAllocation]:
        hist = bars.filter(pl.col("trade_date") <= as_of_date)
        if hist.is_empty():
            return []
        as_of = _as_date(as_of_date)
        short, long, vol_w, ma_w, mix, use_r2, use_ma = self._windows()
        need = max(short, long, vol_w, ma_w, _LIQ_WINDOW, _INDICATOR_LONG) + 2
        dates = hist.select(pl.col("trade_date").unique().sort()).to_series()
        if dates.len() < need:
            return []
        if _as_date(dates[-1]) != as_of:
            return []
        tail = hist.filter(pl.col("trade_date") >= dates[-need])
        candidates = _candidates_from_tail(
            tail,
            as_of,
            short=short,
            long=long,
            vol_w=vol_w,
            ma_w=ma_w,
            short_mix=mix,
            use_r2=use_r2,
            use_ma=use_ma,
        )
        if not candidates:
            return []
        incumbents = _incumbents(current_weights)
        chosen = _choose(candidates, incumbents, self._top_k(), self._rank_buffer(), self._industry_cap(), self._corr_cap())
        if not chosen:
            return []
        weights = _cap_weights([item.vol_size for item in chosen])
        guard = self._limit_guard()
        stop = self._stop_loss()
        orders: list[TargetAllocation] = []
        for item, weight in zip(chosen, weights, strict=True):
            orders.append(
                TargetAllocation(
                    symbol=item.symbol,
                    target_weight=float(weight),
                    asset_type="ETF",
                    score=float(item.score),
                    limit_guard_pct=guard,
                    stop_loss_pct=stop,
                    take_profit_pct=None,
                    indicators={
                        "ret_20d_pct": float(item.ret_20 * 100.0),
                        "ret_60d_pct": float(item.ret_60 * 100.0),
                        "vol_20d_ann": float(item.vol_20),
                        "mom_score": float(item.score),
                        "ma_ratio": float(item.ma_ratio),
                    },
                    rationale=_rationale(item, float(weight), short, long, vol_w),
                )
            )
        return orders

    def _windows(self) -> tuple[int, int, int, int, float, bool, bool]:
        short = max(int(self.params.get("mom_short_window", 20)), 5)
        long = max(int(self.params.get("mom_long_window", 60)), short + 1)
        vol_w = max(int(self.params.get("vol_window", 20)), 5)
        ma_w = max(int(self.params.get("ma_window", 20)), 5)
        mix = float(self.params.get("short_mix", 0.5))
        mix = min(max(mix, 0.0), 1.0)
        use_r2 = bool(self.params.get("use_r2", True))
        use_ma = bool(self.params.get("use_ma_filter", True))
        return short, long, vol_w, ma_w, mix, use_r2, use_ma

    def _top_k(self) -> int:
        return max(int(self.params.get("top_k", 5)), 1)

    def _rank_buffer(self) -> int:
        return max(int(self.params.get("rank_buffer", 3)), 0)

    def _industry_cap(self) -> int:
        return max(int(self.params.get("industry_cap", _INDUSTRY_CAP)), 1)

    def _corr_cap(self) -> float:
        return float(self.params.get("corr_cap", _CORR_CAP))

    def _limit_guard(self) -> float:
        return float(self.params.get("limit_guard_pct", _LIMIT_GUARD))

    def _stop_loss(self) -> float | None:
        raw = self.params.get("stop_loss_pct")
        if raw is None:
            return None
        value = float(raw)
        if value <= 0.0:
            return None
        return value


def _incumbents(current_weights: dict[str, float] | None) -> set[str]:
    if not current_weights:
        return set()
    held: set[str] = set()
    for symbol, weight in current_weights.items():
        if weight is None:
            continue
        value = float(weight)
        if _finite(value) and value > _INCUMBENT_WEIGHT:
            held.add(str(symbol))
    return held


def _candidates_from_tail(
    tail: pl.DataFrame,
    as_of: date,
    *,
    short: int,
    long: int,
    vol_w: int,
    ma_w: int,
    short_mix: float,
    use_r2: bool,
    use_ma: bool,
) -> list[_Candidate]:
    frame = (
        tail.filter(
            pl.col("close").is_not_null()
            & pl.col("adj_factor").is_not_null()
            & (pl.col("close") > 0)
            & (pl.col("adj_factor") > 0)
        )
        .with_columns(
            (pl.col("close") * pl.col("adj_factor")).alias("adj_close"),
            pl.col("amount_ccy").fill_null(0.0),
            pl.col("is_suspended").fill_null(False),
        )
        .sort(["symbol", "trade_date"])
    )
    if frame.is_empty():
        return []
    symbols = frame["symbol"].to_list()
    trade_dates = frame["trade_date"].to_list()
    prices = frame["adj_close"].to_numpy()
    amounts = frame["amount_ccy"].to_numpy()
    closes = frame["close"].to_numpy()
    pres = frame["pre_close"].to_numpy()
    ups = frame["up_limit"].to_numpy()
    suspended = frame["is_suspended"].to_list()
    names = frame["name"].to_list()
    industries = frame["industry_l1"].to_list()

    bounds = [0]
    for idx in range(1, len(symbols)):
        if symbols[idx] != symbols[idx - 1]:
            bounds.append(idx)
    bounds.append(len(symbols))

    found: list[_Candidate] = []
    for left, right in zip(bounds, bounds[1:]):
        if _as_date(trade_dates[right - 1]) != as_of:
            continue
        candidate = _score_symbol(
            prices[left:right],
            amounts[left:right],
            float(closes[right - 1]),
            float(pres[right - 1]) if pres[right - 1] is not None else float("nan"),
            float(ups[right - 1]) if ups[right - 1] is not None else float("nan"),
            bool(suspended[right - 1]),
            str(symbols[left]),
            str(names[right - 1] or symbols[left]),
            str(industries[right - 1] or "UNKNOWN"),
            short=short,
            long=long,
            vol_w=vol_w,
            ma_w=ma_w,
            short_mix=short_mix,
            use_r2=use_r2,
            use_ma=use_ma,
        )
        if candidate is not None:
            found.append(candidate)
    found.sort(key=lambda item: (-item.score, item.symbol))
    return found


def _score_symbol(
    prices: np.ndarray,
    amounts: np.ndarray,
    close: float,
    pre_close: float,
    up_limit: float,
    suspended: bool,
    symbol: str,
    name: str,
    industry: str,
    *,
    short: int,
    long: int,
    vol_w: int,
    ma_w: int,
    short_mix: float,
    use_r2: bool,
    use_ma: bool,
) -> _Candidate | None:
    if suspended or prices.size < long + 1:
        return None
    if not _finite(pre_close) or pre_close <= 0.0 or not _finite(close) or close <= 0.0:
        return None
    day_ret = close / pre_close - 1.0
    if day_ret > _MAX_SIGNAL_RET:
        return None
    if _finite(up_limit) and up_limit > 0.0 and close >= up_limit * 0.999:
        return None
    if amounts.size < _LIQ_WINDOW or float(np.mean(amounts[-_LIQ_WINDOW:])) < _LIQ_MIN:
        return None
    returns = prices[1:] / prices[:-1] - 1.0
    ret_s = _window_return(prices, short)
    ret_l = _window_return(prices, long)
    ret_20 = _window_return(prices, _INDICATOR_SHORT)
    ret_60 = _window_return(prices, _INDICATOR_LONG)
    vol_s = _window_vol(returns, vol_w)
    vol_l = _window_vol(returns, long)
    vol_20 = _window_vol(returns, _INDICATOR_SHORT)
    if None in (ret_s, ret_l, ret_20, ret_60, vol_s, vol_l, vol_20):
        return None
    assert ret_s is not None and ret_l is not None and ret_20 is not None
    assert ret_60 is not None and vol_s is not None and vol_l is not None and vol_20 is not None
    if vol_s < _MIN_VOL:
        return None
    if prices.size < ma_w or float(prices[-1]) <= 0.0:
        return None
    ma = float(np.mean(prices[-ma_w:]))
    if not _finite(ma) or ma <= 0.0:
        return None
    ma_ratio = float(prices[-1]) / ma
    if use_ma and ma_ratio <= 1.0:
        return None
    r2 = _path_r2(prices, long)
    score = _blend_score(ret_s, ret_l, vol_s, vol_l, r2, short, long, short_mix, use_r2)
    if not _finite(score) or score <= 0.0:
        return None
    width = min(long, returns.size)
    rets = np.asarray(returns[-width:], dtype=float)
    return _Candidate(
        symbol=symbol,
        name=name,
        industry=industry or "UNKNOWN",
        theme=_theme_key(name),
        score=float(score),
        ret_20=float(ret_20),
        ret_60=float(ret_60),
        vol_20=float(vol_20),
        vol_size=float(vol_s),
        ma_ratio=float(ma_ratio),
        rets=rets,
    )


def _dedup_themes(ranked: list[_Candidate], incumbents: set[str]) -> list[_Candidate]:
    chosen: dict[str, _Candidate] = {}
    for cand in ranked:
        prev = chosen.get(cand.theme)
        if prev is None:
            chosen[cand.theme] = cand
            continue
        if (
            cand.symbol in incumbents
            and prev.symbol not in incumbents
            and cand.score >= prev.score * _THEME_STICK
        ):
            chosen[cand.theme] = cand
    deduped = list(chosen.values())
    deduped.sort(key=lambda item: (-item.score, item.symbol))
    return deduped


def _choose(
    ranked: list[_Candidate],
    incumbents: set[str],
    top_k: int,
    rank_buffer: int,
    industry_cap: int,
    corr_cap: float,
) -> list[_Candidate]:
    ranked = _dedup_themes(ranked, incumbents)
    corr = _corr_matrix([item.rets for item in ranked])
    pool: list[_Candidate] = []
    pool_idx: list[int] = []
    industry_counts: dict[str, int] = {}
    limit = top_k + rank_buffer
    for idx, cand in enumerate(ranked):
        if len(pool) >= limit:
            break
        if industry_counts.get(cand.industry, 0) >= industry_cap:
            continue
        if any(
            _finite(float(corr[idx, prev])) and float(corr[idx, prev]) >= corr_cap
            for prev in pool_idx
        ):
            continue
        pool.append(cand)
        pool_idx.append(idx)
        industry_counts[cand.industry] = industry_counts.get(cand.industry, 0) + 1
    return _hysteresis(pool, incumbents, top_k, rank_buffer)


def _hysteresis(
    pool: list[_Candidate],
    incumbents: set[str],
    top_k: int,
    rank_buffer: int,
) -> list[_Candidate]:
    if not pool:
        return []
    eligible_rank = top_k + rank_buffer
    kept = [idx for idx, cand in enumerate(pool) if idx < eligible_rank and cand.symbol in incumbents]
    if len(kept) > top_k:
        kept = kept[:top_k]
    chosen = set(kept)
    for idx in range(min(top_k, len(pool))):
        if len(chosen) >= top_k:
            break
        chosen.add(idx)
    return [pool[idx] for idx in sorted(chosen)]


def _rationale(item: _Candidate, weight: float, short: int, long: int, vol_w: int) -> str:
    return (
        f"{item.name}（{item.symbol}）多周期风险调整动量得分 {item.score:.2f}，"
        f"近20日复权收益 {item.ret_20 * 100.0:.1f}%、近60日复权收益 {item.ret_60 * 100.0:.1f}%，"
        f"20日年化波动 {item.vol_20:.1%}，均线比 {item.ma_ratio:.3f}。"
        f"打分使用短窗 {short} 日、长窗 {long} 日、波动窗 {vol_w} 日。"
        f"流动性、停牌、涨幅、主题与{item.industry}行业及相关性约束已通过，"
        f"按波动倒数配置目标权重 {weight:.1%}。"
    )
